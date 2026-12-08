import pandas as pd
import subprocess
import argparse
import sys
import re
from openpyxl.styles import PatternFill
import concurrent.futures

NODE_SCRIPT_PATH = "remote-runner/modules/curl-fetch/main.js"

def parse_args():
    parser = argparse.ArgumentParser(description="Bulk URL Tester")
    parser.add_argument("--input", help="Path to input Excel file")
    parser.add_argument("--output", help="Path to output Excel file")
    parser.add_argument("--column", type=str, default="E", help="Excel column letter containing URLs (default: E)")
    parser.add_argument("--has-header", action="store_true", help="Skip the first row if it contains a header")
    parser.add_argument("--threads", type=int, default=20, help="Number of parallel threads (default: 20)")
    parser.add_argument("--timeout", type=int, default=15, help="Curl timeout in seconds (default: 15)")
    parser.add_argument("--max-redirects", type=int, default=5, help="Maximum number of redirects to follow (default: 5)")
    return parser.parse_args()

def col2num(col):
    num = 0
    for c in col.upper():
        num = num * 26 + (ord(c) - ord('A')) + 1
    return num - 1

def test_url(url, timeout, max_redirects):
    print(f"Testing {url} ...")
    cmd = [
        "node",
        NODE_SCRIPT_PATH,
        url,
        "--timeout", str(timeout),
        "--follow",
        "--max-redirects", str(max_redirects),
        "--show-error",
        "--smart-fallback",
        "--browser"
    ]
    try:
        # We use errors="replace" so binary downloads don't throw UnicodeDecodeError
        # We also enforce a hard OS-level timeout (timeout + 5) to prevent zombie Node processes
        result = subprocess.run(
            cmd, 
            capture_output=True, 
            text=True, 
            encoding="utf8", 
            errors="replace",
            timeout=(timeout * 8) + 20
        )
        
        # If node crashes or the script isn't found
        if result.returncode != 0 and not result.stdout.startswith("Original Status:"):
            return {
                "success": False,
                "orig_status": "Error",
                "http_status": "Skipped",
                "https_status": "Skipped",
                "error": result.stderr.strip() or f"Process exited with code {result.returncode}",
                "body": "",
                "final_state": "Failed"
            }
        
        # Split strictly on the body separator to prevent HTML regex bleeding
        parts = result.stdout.split('===BODY===\n', 1)
        headers_block = parts[0]
        body = parts[1].strip() if len(parts) > 1 else ""
        
        orig_match = re.search(r'^Original Status: (.+)$', headers_block, re.MULTILINE)
        http_match = re.search(r'^Base HTTP Status: (.+)$', headers_block, re.MULTILINE)
        https_match = re.search(r'^Base HTTPS Status: (.+)$', headers_block, re.MULTILINE)
        state_match = re.search(r'^Final State: (.+)$', headers_block, re.MULTILINE)
        error_match = re.search(r'^Error: (.*)$', headers_block, re.MULTILINE)
        
        orig_status = orig_match.group(1) if orig_match else "Unknown"
        http_status = http_match.group(1) if http_match else "Skipped"
        https_status = https_match.group(1) if https_match else "Skipped"
        final_state = state_match.group(1) if state_match else "Failed"
        
        # Rename the state for clarity
        if final_state == "Base Recovered":
            final_state = "Base Online (Page Dead)"
            
        error_msg = error_match.group(1) if error_match else ""
            
        return {
            "success": final_state == "Success",
            "orig_status": orig_status,
            "http_status": http_status,
            "https_status": https_status,
            "error": error_msg,
            "body": body,
            "final_state": final_state
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "orig_status": "Error",
            "http_status": "Skipped",
            "https_status": "Skipped",
            "error": "Thread Timeout: The Node process completely froze.",
            "body": "",
            "final_state": "Failed"
        }
    except Exception as e:
        return {
            "success": False,
            "orig_status": "Error",
            "http_status": "Skipped",
            "https_status": "Skipped",
            "error": str(e),
            "body": "",
            "final_state": "Failed"
        }

def main():
    args = parse_args()

    input_file = args.input
    if not input_file:
        input_file = input("Enter the path to the input Excel file: ").strip()

    output_file = args.output
    if not output_file:
        output_file = input("Enter the path to the output Excel file: ").strip()
        if not output_file:
            output_file = "url_report.xlsx"

    col_index = col2num(args.column)

    try:
        print(f"Reading {input_file}...")
        header_row = 0 if args.has_header else None
        df = pd.read_excel(input_file, header=header_row)
    except Exception as e:
        print(f"Failed to read input file: {e}")
        sys.exit(1)

    if df.shape[1] <= col_index:
        print(f"Error: Input file does not have a Column {args.column}.")
        sys.exit(1)
    
    # Initialize the new columns in the original DataFrame to prevent data loss
    df["Target Status"] = ""
    df["Fallback Domain HTTP"] = ""
    df["Fallback Domain HTTPS"] = ""
    df["HTTPS Secured?"] = ""
    df["Error Details"] = ""
    df["Verdict"] = ""
    df["Page Preview"] = ""

    summary = {
        "Total": 0,
        "Success": 0,
        "Protocol_Mismatch": 0,
        "Invalid_Cert": 0,
        "Base_Online_Page_Dead": 0,
        "Client_Error_4xx": 0,
        "Server_Error_5xx": 0,
        "Unreachable_000": 0,
        "Unknown_Error": 0
    }

    # Queue of row indexes and their urls
    processed_urls = []
    for idx, row in df.iterrows():
        raw_url = str(row.iloc[col_index])
        if not raw_url or raw_url.lower() == 'nan' or raw_url.lower() == 'url':
            continue
            
        url = raw_url.strip()
        if not url.startswith('http'):
            url = 'https://' + url
            
        processed_urls.append((idx, raw_url, url))
        
    summary["Total"] = len(processed_urls)
    
    def process_url(item):
        idx, raw_url, url = item
        res_data = test_url(url, args.timeout, args.max_redirects)
        return idx, raw_url, url, res_data

    print(f"Testing {summary['Total']} URLs with {args.threads} parallel threads...")

    # A map of row_idx to the Verdict for coloring later
    row_verdicts = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.threads) as executor:
        for idx, raw_url, url, res_data in executor.map(process_url, processed_urls):
            detailed_state = res_data["final_state"]
            if detailed_state == "Failed":
                if res_data["orig_status"].startswith("4"):
                    detailed_state = "Client Error (4xx)"
                elif res_data["orig_status"].startswith("5"):
                    detailed_state = "Server Error (5xx)"
                elif res_data["orig_status"] == "000":
                    detailed_state = "Unreachable (000)"
                else:
                    detailed_state = "Unknown Error"

            ssl_valid = "Unknown (Failed)"
            if detailed_state in ("Invalid Cert", "Protocol Mismatch (Cert Invalid)"):
                ssl_valid = "No (Bypassed)"
            elif detailed_state == "Protocol Mismatch":
                # Protocol was swapped — determine cert status from swap direction
                if url.startswith("http://"):
                    # Swapped HTTP→HTTPS, cert was valid
                    ssl_valid = "Yes"
                else:
                    # Swapped HTTPS→HTTP, served over plain HTTP
                    ssl_valid = "No (HTTP Only)"
            elif url.startswith("http://"):
                ssl_valid = "No (HTTP Only)"
            elif url.startswith("https://") and res_data["orig_status"] not in ("000", "Error", "Unknown"):
                ssl_valid = "Yes"
                
            # Write results back to the DataFrame at the original index
            df.at[idx, "Target Status"] = res_data["orig_status"]
            df.at[idx, "Fallback Domain HTTP"] = res_data["http_status"]
            df.at[idx, "Fallback Domain HTTPS"] = res_data["https_status"]
            df.at[idx, "HTTPS Secured?"] = ssl_valid
            df.at[idx, "Error Details"] = res_data["error"]
            df.at[idx, "Verdict"] = detailed_state
            
            body_preview = res_data["body"][:500] + ("..." if len(res_data["body"]) > 500 else "")
            df.at[idx, "Page Preview"] = body_preview
            
            # Store the verdict for this row to color it
            row_verdicts[idx] = detailed_state

            if detailed_state == "Success":
                summary["Success"] += 1
            elif detailed_state in ("Protocol Mismatch", "Protocol Mismatch (Cert Invalid)"):
                summary["Protocol_Mismatch"] += 1
            elif detailed_state == "Invalid Cert":
                summary["Invalid_Cert"] += 1
            elif detailed_state == "Base Online (Page Dead)":
                summary["Base_Online_Page_Dead"] += 1
            elif detailed_state == "Client Error (4xx)":
                summary["Client_Error_4xx"] += 1
            elif detailed_state == "Server Error (5xx)":
                summary["Server_Error_5xx"] += 1
            elif detailed_state == "Unreachable (000)":
                summary["Unreachable_000"] += 1
            else:
                summary["Unknown_Error"] += 1
        
    print("Generating report...")
    summary_df = pd.DataFrame([summary])

    legend_data = [
        {"Term": "Success", "Color": "Green", "Meaning": "The URL works perfectly and returned a valid web page."},
        {"Term": "Protocol Mismatch", "Color": "Teal", "Meaning": "The URL uses the wrong protocol (e.g., HTTP on an HTTPS port). The page was reached by swapping the protocol."},
        {"Term": "Protocol Mismatch (Cert Invalid)", "Color": "Dark Teal", "Meaning": "Same as Protocol Mismatch, but the server's SSL certificate is also invalid, expired, or self-signed."},
        {"Term": "Invalid Cert", "Color": "Orange", "Meaning": "The URL works, but the site's SSL certificate is invalid, expired, or self-signed."},
        {"Term": "Base Online (Page Dead)", "Color": "Yellow", "Meaning": "The exact URL failed, but the core domain (e.g., example.com) is online and reachable."},
        {"Term": "Client Error (4xx)", "Color": "Light Blue", "Meaning": "The server is reachable, but the page doesn't exist (404) or access is denied (403)."},
        {"Term": "Server Error (5xx)", "Color": "Purple", "Meaning": "The server is reachable, but it crashed or is overloaded (500, 502, 503)."},
        {"Term": "Unreachable (000)", "Color": "Red", "Meaning": "The server is completely unreachable (DNS error, connection timeout, server offline)."},
        {"Term": "Unknown Error", "Color": "Grey", "Meaning": "An unexpected error occurred."}
    ]
    legend_df = pd.DataFrame(legend_data)

    with pd.ExcelWriter(output_file, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Results', index=False)
        summary_df.to_excel(writer, sheet_name='Summary', index=False)
        legend_df.to_excel(writer, sheet_name='Summary', startrow=4, index=False)
        
        workbook = writer.book
        worksheet = writer.sheets['Results']
        summary_sheet = writer.sheets['Summary']
        
        for col in summary_sheet.columns:
            max_length = 0
            column = col[0].column_letter
            for cell in col:
                try:
                    if cell.value and len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = (max_length + 2)
            summary_sheet.column_dimensions[column].width = min(adjusted_width, 100)
        
        green_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
        teal_fill = PatternFill(start_color="B2DFDB", end_color="B2DFDB", fill_type="solid")
        dark_teal_fill = PatternFill(start_color="80CBC4", end_color="80CBC4", fill_type="solid")
        yellow_fill = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")
        orange_fill = PatternFill(start_color="FFC000", end_color="FFC000", fill_type="solid")
        red_fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
        blue_fill = PatternFill(start_color="BDD7EE", end_color="BDD7EE", fill_type="solid")
        purple_fill = PatternFill(start_color="E4DFEC", end_color="E4DFEC", fill_type="solid")
        grey_fill = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
        
        # Note: openpyxl rows are 1-indexed. Row 1 is the header.
        for row in range(2, worksheet.max_row + 1):
            # df indices are 0-based. row 2 in excel corresponds to idx 0 in df
            idx = row - 2
            
            # If the row was processed, it has a verdict
            if idx in row_verdicts:
                state = row_verdicts[idx]
                fill = None
                if state == "Success":
                    fill = green_fill
                elif state == "Protocol Mismatch":
                    fill = teal_fill
                elif state == "Protocol Mismatch (Cert Invalid)":
                    fill = dark_teal_fill
                elif state == "Invalid Cert":
                    fill = orange_fill
                elif state == "Base Online (Page Dead)":
                    fill = yellow_fill
                elif state == "Client Error (4xx)":
                    fill = blue_fill
                elif state == "Server Error (5xx)":
                    fill = purple_fill
                elif state == "Unreachable (000)":
                    fill = red_fill
                else:
                    fill = grey_fill
                    
                if fill:
                    for col in range(1, worksheet.max_column + 1):
                        worksheet.cell(row=row, column=col).fill = fill

    print(f"Report saved to {output_file}")

if __name__ == "__main__":
    main()
