import re
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
from flask import Flask, render_template, request, send_file
from netmiko import ConnectHandler

app = Flask(__name__)

# =========================
# PARSING HELPERS
# =========================
def extract_field(text, field):
    pattern = rf"^{re.escape(field)}\s*:\s*(.+)$"
    match = re.search(pattern, text, re.MULTILINE)
    return match.group(1).strip() if match else ""


def parse_show_system(output):
    return {
        "Hostname": extract_field(output, "Hostname"),
        "System Description": extract_field(output, "System Description"),
        "ArubaOS-CX Version": extract_field(output, "ArubaOS-CX Version"),
        "Up Time": extract_field(output, "Up Time"),
    }


def parse_show_vsf(output):
    data = {
        "Topology": extract_field(output, "Topology"),
        "VSF Members": []
    }

    for line in output.splitlines():
        line = line.strip()
        match = re.match(r"^(\d+)\s+([0-9a-f:]+)\s+(\S+)\s+(\S+)$", line, re.IGNORECASE)
        if match:
            data["VSF Members"].append({
                "ID": match.group(1),
                "Mac Address": match.group(2),
                "Type": match.group(3),
                "Status": match.group(4),
            })

    return data


def parse_show_images(output):
    primary_match = re.search(
        r"ArubaOS-CX Primary Image.*?Version\s*:\s*([^\n]+)",
        output,
        re.DOTALL
    )
    secondary_match = re.search(
        r"ArubaOS-CX Secondary Image.*?Version\s*:\s*([^\n]+)",
        output,
        re.DOTALL
    )
    active_match = re.search(r"Active Image\s*:\s*([^\n]+)", output)

    return {
        "Primary Image Version": primary_match.group(1).strip() if primary_match else "",
        "Secondary Image Version": secondary_match.group(1).strip() if secondary_match else "",
        "Active Image": active_match.group(1).strip() if active_match else "",
    }


# =========================
# SWITCH COLLECTION
# =========================
def collect_switch_data(ip, username, password):
    result = {
        "IP": ip,
        "Hostname": "",
        "System Description": "",
        "ArubaOS-CX Version": "",
        "Up Time": "",
        "Topology": "",
        "VSF Members": [],
        "Primary Image Version": "",
        "Secondary Image Version": "",
        "Active Image": "",
        "Status": "Success",
    }

    device = {
        "device_type": "aruba_aoscx",
        "host": ip,
        "username": username,
        "password": password,
        "fast_cli": False,
        "conn_timeout": 10,
        "auth_timeout": 10,
        "banner_timeout": 15,
    }

    connection = None
    try:
        connection = ConnectHandler(**device)

        system_output = connection.send_command("show system")
        vsf_output = connection.send_command("show vsf")
        images_output = connection.send_command("show images")

        result.update(parse_show_system(system_output))
        result.update(parse_show_images(images_output))

        vsf_data = parse_show_vsf(vsf_output)
        result["Topology"] = vsf_data.get("Topology", "")
        result["VSF Members"] = vsf_data.get("VSF Members", [])

    except Exception as e:
        result["Status"] = f"Failed: {type(e).__name__}: {e}"

    finally:
        if connection:
            try:
                connection.disconnect()
            except Exception:
                pass

    return result


def collect_all_switches(switches, username, password):
    if not switches:
        return []

    results = [None] * len(switches)
    max_workers = min(10, len(switches))

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(collect_switch_data, ip, username, password): idx
            for idx, ip in enumerate(switches)
        }

        for future in as_completed(futures):
            idx = futures[future]
            results[idx] = future.result()

    return results


def flatten_results_for_excel(results):
    rows = []

    for r in results:
        vsf_members = []
        for member in r.get("VSF Members", []):
            vsf_members.append(
                f"ID {member.get('ID', '')} | "
                f"{member.get('Mac Address', '')} | "
                f"{member.get('Type', '')} | "
                f"{member.get('Status', '')}"
            )

        rows.append({
            "IP": r.get("IP", ""),
            "Hostname": r.get("Hostname", ""),
            "System Description": r.get("System Description", ""),
            "ArubaOS-CX Version": r.get("ArubaOS-CX Version", ""),
            "Up Time": r.get("Up Time", ""),
            "Topology": r.get("Topology", ""),
            "VSF Members": "\n".join(vsf_members),
            "Primary Image Version": r.get("Primary Image Version", ""),
            "Secondary Image Version": r.get("Secondary Image Version", ""),
            "Active Image": r.get("Active Image", ""),
            "Status": r.get("Status", ""),
        })

    return rows


# =========================
# FLASK ROUTES
# =========================
@app.route("/", methods=["GET", "POST"])
def index():
    results = []
    switches_text = ""
    username = ""

    if request.method == "POST":
        switches_text = request.form.get("switches", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        switches = [line.strip() for line in switches_text.splitlines() if line.strip()]

        if switches and username and password:
            results = collect_all_switches(switches, username, password)

    return render_template(
        "index.html",
        results=results,
        switches_text=switches_text,
        username=username
    )


@app.route("/download", methods=["POST"])
def download_excel():
    switches_text = request.form.get("switches", "").strip()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()

    switches = [line.strip() for line in switches_text.splitlines() if line.strip()]

    if not (switches and username and password):
        return "Missing switches, username, or password", 400

    results = collect_all_switches(switches, username, password)
    excel_rows = flatten_results_for_excel(results)

    df = pd.DataFrame(excel_rows)

    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Switch Report")

        worksheet = writer.sheets["Switch Report"]
        for column_cells in worksheet.columns:
            max_length = 0
            column_letter = column_cells[0].column_letter
            for cell in column_cells:
                try:
                    cell_length = len(str(cell.value)) if cell.value else 0
                    if cell_length > max_length:
                        max_length = cell_length
                except Exception:
                    pass
            worksheet.column_dimensions[column_letter].width = min(max_length + 2, 50)

    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="aruba_switch_report.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


if __name__ == "__main__":
    app.run(debug=True)