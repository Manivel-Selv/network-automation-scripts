import os
import re
import time
import paramiko
from getpass import getpass
from openpyxl import load_workbook, Workbook

# =========================
# Paths
# =========================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "Logs")
EXCEL_FILE = os.path.join(BASE_DIR, "fortigate_psu.xlsx")
INPUT_FILE = os.path.join(BASE_DIR, "Input.txt")

GOOD_SHEET = "PSU Goodones"
FAULTY_SHEET = "Faulty details"
LOGIN_FAILED_SHEET = "Login Failed"

os.makedirs(LOG_DIR, exist_ok=True)


def ensure_excel_file():
    """
    Use existing fortigate_psu.xlsx.
    Only create it if it does not exist.
    """
    if not os.path.exists(EXCEL_FILE):
        wb = Workbook()

        ws = wb.active
        ws.title = GOOD_SHEET
        ws.append(["Host Name", "PSU1", "PSU2", "Login Cred"])

        ws_faulty = wb.create_sheet(FAULTY_SHEET)
        ws_faulty.append(["Host Name", "PSU1", "PSU2", "Login Cred"])

        ws_failed = wb.create_sheet(LOGIN_FAILED_SHEET)
        ws_failed.append(["Host Name", "Remarks"])

        wb.save(EXCEL_FILE)


def ensure_output_sheets():
    """
    Make sure required sheets exist in the same workbook.
    """
    wb = load_workbook(EXCEL_FILE)

    expected_headers = {
        GOOD_SHEET: ["Host Name", "PSU1", "PSU2", "Login Cred"],
        FAULTY_SHEET: ["Host Name", "PSU1", "PSU2", "Login Cred"],
        LOGIN_FAILED_SHEET: ["Host Name", "Remarks"]
    }

    for sheet_name, headers in expected_headers.items():
        if sheet_name not in wb.sheetnames:
            ws = wb.create_sheet(sheet_name)
            ws.append(headers)

    wb.save(EXCEL_FILE)


def clear_output_sheets():
    """
    Clear old result data from output sheets in the same workbook.
    """
    wb = load_workbook(EXCEL_FILE)

    expected_headers = {
        GOOD_SHEET: ["Host Name", "PSU1", "PSU2", "Login Cred"],
        FAULTY_SHEET: ["Host Name", "PSU1", "PSU2", "Login Cred"],
        LOGIN_FAILED_SHEET: ["Host Name", "Remarks"]
    }

    for sheet_name, headers in expected_headers.items():
        ws = wb[sheet_name]
        ws.delete_rows(1, ws.max_row)
        ws.append(headers)

    wb.save(EXCEL_FILE)


def load_devices():
    devices = []

    if not os.path.exists(INPUT_FILE):
        return devices

    with open(INPUT_FILE, "r", encoding="utf-8") as f:
        for line in f:
            host_name = line.strip()
            if host_name:
                devices.append({"host_name": host_name})

    return devices


def append_row(sheet_name, row_data):
    wb = load_workbook(EXCEL_FILE)
    ws = wb[sheet_name]
    ws.append(row_data)
    wb.save(EXCEL_FILE)


def get_device_log_file(host_name):
    safe_name = re.sub(r'[\\/:*?"<>|]', "_", host_name)
    return os.path.join(LOG_DIR, f"{safe_name}.log")


def write_device_log(host_name, content):
    with open(get_device_log_file(host_name), "a", encoding="utf-8") as f:
        f.write(content + "\n")
        f.write("=" * 80 + "\n")


def read_output(shell, wait=2):
    time.sleep(wait)
    output = ""

    while shell.recv_ready():
        output += shell.recv(65535).decode("utf-8", errors="ignore")
        time.sleep(0.3)

    return output


def parse_sensor_output(output):
    psu1 = "Unknown"
    psu2 = "Unknown"

    for line in output.splitlines():
        line_clean = line.strip()

        if "PSU [1]" in line_clean:
            if line_clean.upper().endswith("OK"):
                psu1 = "ok"
            else:
                psu1 = "Not ok"

        if "PSU [2]" in line_clean:
            if line_clean.upper().endswith("OK"):
                psu2 = "ok"
            else:
                psu2 = "Not ok"

    return psu1, psu2


def run_sensor_command(host_name, username, password):
    client = None

    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        client.connect(
            hostname=host_name,
            username=username,
            password=password,
            port=22,
            timeout=30,
            banner_timeout=30,
            auth_timeout=30,
            look_for_keys=False,
            allow_agent=False
        )

        shell = client.invoke_shell()
        time.sleep(2)

        initial = read_output(shell, wait=2)

        shell.send("config global\n")
        output1 = read_output(shell, wait=2)

        shell.send("execute sensor detail\n")
        output2 = read_output(shell, wait=3)

        shell.send("end\n")
        output3 = read_output(shell, wait=1)

        full_output = initial + output1 + output2 + output3

        write_device_log(
            host_name,
            f"Username: {username}\nRaw Output:\n{full_output}"
        )

        return full_output, None

    except paramiko.AuthenticationException:
        return None, "Authentication failed"
    except Exception as e:
        return None, str(e)
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass


def process_devices(devices, username, password, cred_label):
    failed_devices = []

    for device in devices:
        host_name = device["host_name"]

        print(f"Checking {host_name} using {cred_label}...")

        output, error = run_sensor_command(host_name, username, password)

        if error:
            print(f"Failed on {host_name} using {cred_label} -> {error}")
            write_device_log(host_name, f"RESULT: FAILED using {cred_label} | Error: {error}")
            failed_devices.append({
                "host_name": host_name,
                "reason": error
            })
            continue

        psu1, psu2 = parse_sensor_output(output)
        print(f"SUCCESS -> PSU1={psu1} PSU2={psu2}")

        row = [host_name, psu1, psu2, cred_label]

        if psu1.lower() == "ok" and psu2.lower() == "ok":
            append_row(GOOD_SHEET, row)
            write_device_log(host_name, f"FINAL SHEET: {GOOD_SHEET}")
        else:
            append_row(FAULTY_SHEET, row)
            write_device_log(host_name, f"FINAL SHEET: {FAULTY_SHEET}")

    return failed_devices


def write_login_failed(devices, remarks):
    wb = load_workbook(EXCEL_FILE)
    ws = wb[LOGIN_FAILED_SHEET]

    for device in devices:
        final_remark = f"{remarks} | Last error: {device.get('reason', 'Unknown error')}"
        ws.append([device["host_name"], final_remark])
        write_device_log(device["host_name"], f"FINAL SHEET: {LOGIN_FAILED_SHEET}\nRemarks: {final_remark}")

    wb.save(EXCEL_FILE)


def main():
    ensure_excel_file()
    ensure_output_sheets()
    clear_output_sheets()

    devices = load_devices()

    if not devices:
        print("No devices found in Input.txt")
        return

    print("FortiGate PSU Validation Script")
    print("-" * 50)
    print(f"Total devices found: {len(devices)}")

    user1 = input("Enter primary username: ").strip()
    pass1 = getpass("Enter primary password: ")

    failed_primary = process_devices(devices, user1, pass1, "Primary")

    if failed_primary:
        print("\nRetrying failed devices with secondary credentials...\n")
        user2 = input("Enter secondary username: ").strip()
        pass2 = getpass("Enter secondary password: ")

        failed_secondary = process_devices(failed_primary, user2, pass2, "Secondary")

        if failed_secondary:
            write_login_failed(failed_secondary, "Failed with both primary and secondary credentials")

    print("\nScript completed successfully.")
    print(f"Excel updated: {EXCEL_FILE}")
    print(f"Logs saved in: {LOG_DIR}")


if __name__ == "__main__":
    main()