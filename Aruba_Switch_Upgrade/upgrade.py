import os
import re
import csv
import time
import getpass
import logging
import platform
import subprocess
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

from netmiko import ConnectHandler
from netmiko.exceptions import NetMikoTimeoutException, NetMikoAuthenticationException


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_FILE = os.path.join(BASE_DIR, "input", "input.txt")
COMMAND_FILE = os.path.join(BASE_DIR, "input", "command.txt")
OUTPUT_CSV = os.path.join(BASE_DIR, "output", "Aruba_Switch_Upgrade.csv")
LOG_DIR = os.path.join(BASE_DIR, "logs")

EXPECTED_SUFFIX = "10.13.1161"
SFTP_HOST = "10.130.82.100"
SFTP_FILE = "ArubaOS-CX_6400-6300_10_13_1161.swi"
DNS_SERVER = "100.64.1.242"

LOGIN_TIMEOUT = 300
COMMAND_TIMEOUT = 300
PING_TIMEOUT = 1800
PING_INTERVAL = 10
POST_PING_DELAY = 350

MAX_WORKERS = 5
SFTP_MAX_WORKERS = 2

CSV_HEADERS = ["DEVICE NAME", "CURRENT VERSION", "UPGRADED VERSION", "REMARKS"]

CSV_LOCK = threading.Lock()


def setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    log_file = os.path.join(
        LOG_DIR, f"upgrade_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler()
        ]
    )
    logging.info("Logging started")
    logging.info("Log file: %s", log_file)


def wait_with_progress(seconds, hostname, message, interval=30):
    remaining = seconds
    while remaining > 0:
        logging.info("%s: %s - %s seconds remaining", hostname, message, remaining)
        sleep_time = interval if remaining >= interval else remaining
        time.sleep(sleep_time)
        remaining -= sleep_time


def read_hosts(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Input file not found: {path}")

    hosts = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            value = line.strip()
            if value and not value.startswith("#"):
                hosts.append(value)

    if not hosts:
        raise ValueError("No hosts found in input.txt")

    return hosts


def read_command_sections(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Command file not found: {path}")

    sections = {}
    current = None

    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()

            if not line or line.startswith("#"):
                continue

            if line.startswith("[") and line.endswith("]"):
                current = line[1:-1].strip().upper()
                sections[current] = []
                continue

            if current is None:
                raise ValueError(f"Command found outside section: {line}")

            sections[current].append(line)

    for required in ["PRECHECK", "PREPARE", "POSTCHECK"]:
        if required not in sections:
            raise ValueError(f"Missing [{required}] section in command.txt")

    return sections


def normalize_header(header):
    return str(header).replace("\ufeff", "").strip().upper()


def detect_csv_dialect(path, encoding):
    with open(path, "r", encoding=encoding, newline="") as f:
        sample = f.read(4096)
        if not sample.strip():
            raise ValueError("CSV file is empty")

    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        return dialect
    except Exception:
        class SimpleDialect(csv.Dialect):
            delimiter = "\t" if "\t" in sample else ","
            quotechar = '"'
            doublequote = True
            skipinitialspace = True
            lineterminator = "\n"
            quoting = csv.QUOTE_MINIMAL
        return SimpleDialect


def load_csv_unlocked():
    if not os.path.exists(OUTPUT_CSV):
        raise FileNotFoundError(f"CSV file not found: {OUTPUT_CSV}")

    encodings_to_try = ["utf-8-sig", "cp1252", "latin-1"]
    last_error = None

    for enc in encodings_to_try:
        try:
            with open(OUTPUT_CSV, "rb") as fb:
                signature = fb.read(4)
                if signature.startswith(b"PK\x03\x04"):
                    raise ValueError(
                        "Output file is actually an Excel/XLSX file, not a real CSV. "
                        "Please export/save it as CSV UTF-8."
                    )

            dialect = detect_csv_dialect(OUTPUT_CSV, enc)

            with open(OUTPUT_CSV, "r", newline="", encoding=enc) as f:
                reader = csv.DictReader(f, dialect=dialect)
                raw_headers = reader.fieldnames or []
                raw_rows = list(reader)

            normalized_headers = [normalize_header(h) for h in raw_headers]

            for header in CSV_HEADERS:
                if header not in normalized_headers:
                    raise ValueError(f"Missing required CSV header: {header}")

            rows = []
            for raw_row in raw_rows:
                row = {}
                for key, value in raw_row.items():
                    row[normalize_header(key)] = value if value is not None else ""
                rows.append(row)

            return CSV_HEADERS, rows

        except Exception as exc:
            last_error = exc

    raise last_error


def save_csv_unlocked(headers, rows):
    attempts = 5
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            with open(OUTPUT_CSV, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
                writer.writeheader()

                for row in rows:
                    clean_row = {}
                    for header in CSV_HEADERS:
                        clean_row[header] = row.get(header, "")
                    writer.writerow(clean_row)
            return

        except PermissionError as exc:
            last_error = exc
            logging.warning(
                "CSV file is locked/open (attempt %s/%s). Close the file and retrying in 2 seconds.",
                attempt, attempts
            )
            time.sleep(2)

    raise PermissionError(
        f"Unable to write to {OUTPUT_CSV}. Please close the CSV file if it is open in Excel or another program."
    ) from last_error


def get_or_create_row(rows, hostname):
    for row in rows:
        device_name = row.get("DEVICE NAME", "").strip()
        if device_name.lower() == hostname.strip().lower():
            return row

    row = {
        "DEVICE NAME": hostname,
        "CURRENT VERSION": "",
        "UPGRADED VERSION": "",
        "REMARKS": ""
    }
    rows.append(row)
    return row


def update_csv_row(hostname, current_version=None, upgraded_version=None, remarks=None):
    with CSV_LOCK:
        headers, rows = load_csv_unlocked()
        row = get_or_create_row(rows, hostname)

        if current_version is not None:
            row["CURRENT VERSION"] = current_version

        if upgraded_version is not None:
            row["UPGRADED VERSION"] = upgraded_version

        if remarks is not None:
            row["REMARKS"] = remarks

        save_csv_unlocked(headers, rows)


def parse_show_version(output):
    version_match = re.search(r"Version\s*:\s*(\S+)", output)
    active_match = re.search(r"Active Image\s*:\s*(primary|secondary)", output, re.IGNORECASE)

    version = version_match.group(1).strip() if version_match else None
    active_image = active_match.group(1).strip().lower() if active_match else None

    return version, active_image


def parse_show_images(output):
    primary_match = re.search(
        r"ArubaOS-CX Primary Image.*?Version\s*:\s*(\S+)",
        output,
        re.DOTALL | re.IGNORECASE
    )
    secondary_match = re.search(
        r"ArubaOS-CX Secondary Image.*?Version\s*:\s*(\S+)",
        output,
        re.DOTALL | re.IGNORECASE
    )
    default_match = re.search(r"Default Image\s*:\s*(primary|secondary)", output, re.IGNORECASE)

    primary_version = primary_match.group(1).strip() if primary_match else None
    secondary_version = secondary_match.group(1).strip() if secondary_match else None
    default_image = default_match.group(1).strip().lower() if default_match else None

    return primary_version, secondary_version, default_image


def version_matches_target(version):
    return bool(version and version.endswith(EXPECTED_SUFFIX))


def resolve_hostname_to_ip(hostname):
    try:
        result = subprocess.run(
            ["nslookup", hostname, DNS_SERVER],
            capture_output=True,
            text=True,
            timeout=30
        )

        output = result.stdout + result.stderr
        logging.info("%s: nslookup output using DNS %s:\n%s", hostname, DNS_SERVER, output)

        ip_matches = re.findall(r"Address:\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", output)
        filtered_ips = [ip for ip in ip_matches if ip != DNS_SERVER]

        if not filtered_ips:
            raise RuntimeError(f"{hostname}: No valid IP found from nslookup using DNS {DNS_SERVER}")

        ip = filtered_ips[-1]
        logging.info("%s: Resolved to IP %s using DNS %s", hostname, ip, DNS_SERVER)
        return ip

    except Exception as exc:
        raise RuntimeError(f"{hostname}: Unable to resolve hostname to IP using DNS {DNS_SERVER}: {exc}")


def ping_ip(ip):
    system_name = platform.system().lower()

    if "windows" in system_name:
        cmd = ["ping", "-n", "1", ip]
    else:
        cmd = ["ping", "-c", "1", ip]

    result = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    return result.returncode == 0


def wait_for_reboot_and_return(hostname):
    ip = resolve_hostname_to_ip(hostname)

    logging.info("%s: Waiting for reboot cycle using IP %s", hostname, ip)

    down_seen = False
    start = time.time()

    while time.time() - start < PING_TIMEOUT:
        if not ping_ip(ip):
            down_seen = True
            logging.info("%s: Host is down (reboot observed)", hostname)
            break
        time.sleep(PING_INTERVAL)

    if not down_seen:
        logging.warning("%s: Did not observe host going down, continuing anyway", hostname)

    start = time.time()
    while time.time() - start < PING_TIMEOUT:
        if ping_ip(ip):
            logging.info("%s: Host IP %s is reachable again", hostname, ip)
            wait_with_progress(POST_PING_DELAY, hostname, "Waiting before SSH post-validation", interval=30)
            return True
        time.sleep(PING_INTERVAL)

    return False


def connect_to_switch(hostname, username, password):
    device = {
        "device_type": "aruba_aoscx",
        "host": hostname,
        "username": username,
        "password": password,
        "timeout": LOGIN_TIMEOUT,
        "conn_timeout": LOGIN_TIMEOUT,
        "banner_timeout": LOGIN_TIMEOUT,
        "session_timeout": LOGIN_TIMEOUT,
        "fast_cli": False,
    }

    logging.info("%s: Connecting via SSH", hostname)

    try:
        conn = ConnectHandler(**device)
        logging.info("%s: SSH login successful", hostname)
        return conn
    except NetMikoAuthenticationException:
        raise RuntimeError(f"{hostname}: SSH authentication failed")
    except NetMikoTimeoutException:
        raise RuntimeError(f"{hostname}: SSH connection timed out")
    except Exception as exc:
        raise RuntimeError(f"{hostname}: SSH connection failed: {exc}")


def reconnect_with_retries(hostname, username, password, retries=6, delay=60):
    last_error = None

    for attempt in range(1, retries + 1):
        try:
            logging.info("%s: Reconnect attempt %s/%s", hostname, attempt, retries)
            conn = connect_to_switch(hostname, username, password)
            logging.info("%s: Reconnect successful", hostname)
            return conn
        except Exception as exc:
            last_error = exc
            logging.warning(
                "%s: Reconnect attempt %s/%s failed: %s",
                hostname, attempt, retries, exc
            )
            if attempt < retries:
                wait_with_progress(delay, hostname, "Waiting before next SSH reconnect attempt", interval=10)

    raise RuntimeError(f"{hostname}: SSH reconnect failed after {retries} attempts: {last_error}")


def try_post_validation(hostname, username, password, command_sections):
    try:
        conn = reconnect_with_retries(hostname, username, password, retries=6, delay=60)
        postcheck = run_postcheck(conn, hostname, command_sections)
        disconnect_safely(conn)
        return True, postcheck, None
    except Exception as exc:
        return False, None, str(exc)


def run_pre_post_commands(conn, hostname, commands, section_name):
    outputs = {}

    logging.info("%s: Running [%s] commands", hostname, section_name)

    for cmd in commands:
        logging.info("%s: Executing: %s", hostname, cmd)
        output = conn.send_command(
            cmd,
            read_timeout=COMMAND_TIMEOUT,
            strip_prompt=False,
            strip_command=False
        )
        outputs[cmd] = output

    return outputs


def run_prepare_commands(conn, hostname, commands):
    logging.info("%s: Running [PREPARE] commands", hostname)

    for cmd in commands:
        cmd_lower = cmd.strip().lower()
        logging.info("%s: Executing: %s", hostname, cmd)

        output = conn.send_command_timing(
            cmd,
            read_timeout=120,
            strip_prompt=False,
            strip_command=False
        )
        logging.info("%s: Output for '%s':\n%s", hostname, cmd, output)

        if cmd_lower == "allow-unsafe-updates 30":
            if "Continue (y/n)?" in output:
                confirm_output = conn.send_command_timing(
                    "y",
                    read_timeout=120,
                    strip_prompt=False,
                    strip_command=False
                )
                output += confirm_output
                logging.info("%s: Confirmation output for '%s':\n%s", hostname, cmd, confirm_output)


def run_precheck(conn, hostname, command_sections):
    outputs = run_pre_post_commands(conn, hostname, command_sections["PRECHECK"], "PRECHECK")

    version_output = outputs.get("show version", "")
    images_output = outputs.get("show images", "")
    uptime_output = outputs.get("show uptime", "")

    current_version, active_image = parse_show_version(version_output)
    primary_version, secondary_version, default_image = parse_show_images(images_output)

    logging.info(
        "%s: current=%s active=%s primary=%s secondary=%s default=%s",
        hostname, current_version, active_image, primary_version, secondary_version, default_image
    )

    return {
        "current_version": current_version,
        "active_image": active_image,
        "primary_version": primary_version,
        "secondary_version": secondary_version,
        "default_image": default_image,
        "show_version": version_output,
        "show_images": images_output,
        "show_uptime": uptime_output
    }


def run_postcheck(conn, hostname, command_sections):
    outputs = run_pre_post_commands(conn, hostname, command_sections["POSTCHECK"], "POSTCHECK")

    version_output = outputs.get("show version", "")
    images_output = outputs.get("show images", "")
    uptime_output = outputs.get("show uptime", "")

    current_version, active_image = parse_show_version(version_output)
    primary_version, secondary_version, default_image = parse_show_images(images_output)

    logging.info(
        "%s: postcheck current=%s active=%s primary=%s secondary=%s default=%s",
        hostname, current_version, active_image, primary_version, secondary_version, default_image
    )

    return {
        "current_version": current_version,
        "active_image": active_image,
        "primary_version": primary_version,
        "secondary_version": secondary_version,
        "default_image": default_image,
        "show_version": version_output,
        "show_images": images_output,
        "show_uptime": uptime_output
    }


def copy_image_from_sftp(conn, hostname, sftp_username, sftp_password):
    cmd = f"copy sftp://{sftp_username}@{SFTP_HOST}/{SFTP_FILE} secondary"
    logging.info("%s: Starting SFTP copy using SFTP user '%s'", hostname, sftp_username)

    output = conn.send_command_timing(
        cmd,
        read_timeout=120,
        strip_prompt=False,
        strip_command=False
    )
    logging.info("%s: SFTP copy initial output:\n%s", hostname, output)

    if "password" in output.lower():
        more_output = conn.send_command_timing(
            sftp_password,
            read_timeout=300,
            strip_prompt=False,
            strip_command=False
        )
        output += more_output
        logging.info("%s: SFTP password response output:\n%s", hostname, more_output)

    if "continue" in output.lower() and "(y/n)" in output.lower():
        more_output = conn.send_command_timing(
            "y",
            read_timeout=300,
            strip_prompt=False,
            strip_command=False
        )
        output += more_output
        logging.info("%s: SFTP continue confirmation output:\n%s", hostname, more_output)

    logging.info("%s: SFTP copy command completed", hostname)
    return output


def boot_system(conn, hostname, image_choice):
    if image_choice not in ["primary", "secondary"]:
        raise ValueError(f"{hostname}: Invalid boot image choice: {image_choice}")

    cmd = f"boot system {image_choice}"
    logging.info("%s: Executing: %s", hostname, cmd)

    output = ""
    chunk = conn.send_command_timing(
        cmd,
        read_timeout=30,
        strip_prompt=False,
        strip_command=False
    )
    output += chunk
    logging.info("%s: boot command initial output:\n%s", hostname, chunk)

    for _ in range(5):
        if "Continue (y/n)?" in output:
            break

        more = conn.send_command_timing(
            "\n",
            read_timeout=15,
            strip_prompt=False,
            strip_command=False
        )

        if not more.strip():
            break

        output += more
        logging.info("%s: boot command extra output:\n%s", hostname, more)

    if "Continue (y/n)?" in output:
        confirm = conn.send_command_timing(
            "y",
            read_timeout=120,
            strip_prompt=False,
            strip_command=False
        )
        output += confirm
        logging.info("%s: boot confirmation output:\n%s", hostname, confirm)

        for _ in range(8):
            more = conn.send_command_timing(
                "\n",
                read_timeout=20,
                strip_prompt=False,
                strip_command=False
            )

            if not more.strip():
                break

            output += more
            logging.info("%s: post-confirmation extra output:\n%s", hostname, more)

            if "The system is going down for reboot." in output:
                break

    reboot_indicators = [
        "The system is going down for reboot.",
        "This will reboot the entire switch",
        "render it unavailable",
        "There may be multiple reboots during the update process.",
        "Default boot image set to secondary.",
        "Default boot image set to primary."
    ]

    if not any(indicator in output for indicator in reboot_indicators):
        raise RuntimeError(
            f"{hostname}: Boot command did not show expected reboot confirmation/output. "
            f"Captured output:\n{output}"
        )

    logging.info("%s: Reboot command successfully initiated", hostname)
    return output


def disconnect_safely(conn):
    if conn:
        try:
            conn.disconnect()
        except Exception:
            pass


def classify_host(precheck):
    current_version = precheck["current_version"]
    primary_version = precheck["primary_version"]
    secondary_version = precheck["secondary_version"]

    if version_matches_target(current_version):
        return "already_ok"

    if version_matches_target(primary_version):
        return "boot_primary"

    if version_matches_target(secondary_version):
        return "boot_secondary"

    return "need_sftp"


def process_already_ok(hostname, precheck):
    current_version = precheck["current_version"] or "UNKNOWN"

    update_csv_row(
        hostname,
        current_version=current_version,
        upgraded_version=current_version,
        remarks="SUCCESS - Already running expected version"
    )

    logging.info("%s: Already running expected version", hostname)
    return hostname, "SUCCESS"


def process_boot_existing(hostname, username, password, target_image, command_sections):
    conn = None

    try:
        conn = connect_to_switch(hostname, username, password)
        precheck = run_precheck(conn, hostname, command_sections)

        current_version = precheck["current_version"] or "UNKNOWN"
        update_csv_row(hostname, current_version=current_version)

        run_prepare_commands(conn, hostname, command_sections["PREPARE"])
        boot_system(conn, hostname, target_image)
        update_csv_row(hostname, remarks=f"IN PROGRESS - Reboot initiated via {target_image}")

        disconnect_safely(conn)
        conn = None

        update_csv_row(hostname, remarks=f"IN PROGRESS - Waiting for host to return after booting {target_image}")

        if not wait_for_reboot_and_return(hostname):
            raise RuntimeError(f"{hostname}: Host did not return after reboot")

        success, postcheck, error_text = try_post_validation(hostname, username, password, command_sections)

        if success:
            upgraded_version = postcheck["current_version"] or "UNKNOWN"

            if version_matches_target(upgraded_version):
                update_csv_row(
                    hostname,
                    upgraded_version=upgraded_version,
                    remarks=f"SUCCESS - Booted from {target_image} and upgraded successfully"
                )
                logging.info("%s: Upgrade successful via %s", hostname, target_image)
                return hostname, "SUCCESS"
            else:
                update_csv_row(
                    hostname,
                    upgraded_version=upgraded_version,
                    remarks=f"UPGRADED - SSH POST CHECK COMPLETED BUT VERSION MISMATCH ({upgraded_version})"
                )
                logging.warning("%s: Post-validation completed but target version mismatch", hostname)
                return hostname, "PARTIAL"
        else:
            update_csv_row(
                hostname,
                upgraded_version="UNKNOWN",
                remarks=f"UPGRADED - SSH POST CHECK FAILED ({error_text})"
            )
            logging.warning("%s: Upgrade likely completed, but post-validation SSH failed", hostname)
            return hostname, "PARTIAL"

    except Exception as exc:
        logging.exception("%s: Existing image upgrade failed", hostname)
        update_csv_row(hostname, remarks=f"UNSUCCESS - {str(exc)}")
        return hostname, "FAILED"
    finally:
        disconnect_safely(conn)


def process_sftp_host(hostname, username, password, sftp_username, sftp_password, command_sections):
    conn = None

    try:
        conn = connect_to_switch(hostname, username, password)
        precheck = run_precheck(conn, hostname, command_sections)

        current_version = precheck["current_version"] or "UNKNOWN"
        update_csv_row(hostname, current_version=current_version)

        update_csv_row(hostname, remarks="IN PROGRESS - Copying image from SFTP")
        copy_image_from_sftp(conn, hostname, sftp_username, sftp_password)

        images_output = conn.send_command(
            "show images",
            read_timeout=COMMAND_TIMEOUT,
            strip_prompt=False,
            strip_command=False
        )

        _, secondary_version, _ = parse_show_images(images_output)

        if not version_matches_target(secondary_version):
            raise RuntimeError(f"{hostname}: Target image not found in secondary after SFTP copy")

        run_prepare_commands(conn, hostname, command_sections["PREPARE"])
        boot_system(conn, hostname, "secondary")
        update_csv_row(hostname, remarks="IN PROGRESS - Reboot initiated after SFTP copy")

        disconnect_safely(conn)
        conn = None

        update_csv_row(hostname, remarks="IN PROGRESS - Waiting for host to return after SFTP upgrade")

        if not wait_for_reboot_and_return(hostname):
            raise RuntimeError(f"{hostname}: Host did not return after reboot")

        success, postcheck, error_text = try_post_validation(hostname, username, password, command_sections)

        if success:
            upgraded_version = postcheck["current_version"] or "UNKNOWN"

            if version_matches_target(upgraded_version):
                update_csv_row(
                    hostname,
                    upgraded_version=upgraded_version,
                    remarks="SUCCESS - Copied image from SFTP to secondary and upgraded successfully"
                )
                logging.info("%s: SFTP upgrade successful", hostname)
                return hostname, "SUCCESS"
            else:
                update_csv_row(
                    hostname,
                    upgraded_version=upgraded_version,
                    remarks=f"UPGRADED - SSH POST CHECK COMPLETED BUT VERSION MISMATCH ({upgraded_version})"
                )
                logging.warning("%s: Post-validation completed but target version mismatch after SFTP", hostname)
                return hostname, "PARTIAL"
        else:
            update_csv_row(
                hostname,
                upgraded_version="UNKNOWN",
                remarks=f"UPGRADED - SSH POST CHECK FAILED ({error_text})"
            )
            logging.warning("%s: SFTP upgrade likely completed, but post-validation SSH failed", hostname)
            return hostname, "PARTIAL"

    except Exception as exc:
        logging.exception("%s: SFTP upgrade failed", hostname)
        update_csv_row(hostname, remarks=f"UNSUCCESS - {str(exc)}")
        return hostname, "FAILED"
    finally:
        disconnect_safely(conn)


def run_parallel_jobs(items, worker_function, max_workers):
    results = []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(worker_function, item): item for item in items}

        for future in as_completed(future_map):
            item = future_map[future]
            try:
                result = future.result()
                results.append(result)
            except Exception:
                logging.exception("Worker execution failed unexpectedly for item: %s", item)
                results.append((str(item), "FAILED"))

    return results


def main():
    setup_logging()
    logging.info("Starting Aruba CX direct SSH upgrade automation")
    logging.info("Parallel worker count for normal upgrades: %s", MAX_WORKERS)
    logging.info("Parallel worker count for SFTP upgrades: %s", SFTP_MAX_WORKERS)
    logging.info("Post-ping SSH wait time: %s seconds", POST_PING_DELAY)

    username = input("Enter SSH username: ").strip()
    password = getpass.getpass("Enter SSH password: ")

    hosts = read_hosts(INPUT_FILE)
    command_sections = read_command_sections(COMMAND_FILE)

    logging.info("Loaded %s hosts", len(hosts))
    logging.info("Command sections: %s", list(command_sections.keys()))

    boot_primary_hosts = []
    boot_secondary_hosts = []
    sftp_hosts = []

    for hostname in hosts:
        conn = None
        try:
            logging.info("%s: Starting classification precheck", hostname)
            conn = connect_to_switch(hostname, username, password)
            precheck = run_precheck(conn, hostname, command_sections)

            current_version = precheck["current_version"] or "UNKNOWN"
            update_csv_row(hostname, current_version=current_version)

            classification = classify_host(precheck)

            if classification == "already_ok":
                process_already_ok(hostname, precheck)
            elif classification == "boot_primary":
                boot_primary_hosts.append(hostname)
                update_csv_row(hostname, remarks="PENDING - Target image found in primary")
            elif classification == "boot_secondary":
                boot_secondary_hosts.append(hostname)
                update_csv_row(hostname, remarks="PENDING - Target image found in secondary")
            else:
                sftp_hosts.append(hostname)
                update_csv_row(hostname, remarks="PENDING - Target image not found, SFTP required")

        except Exception as exc:
            logging.exception("%s: Precheck/classification failed", hostname)
            update_csv_row(hostname, remarks=f"UNSUCCESS - {str(exc)}")
        finally:
            disconnect_safely(conn)

    normal_upgrade_items = [("primary", h) for h in boot_primary_hosts] + [("secondary", h) for h in boot_secondary_hosts]

    def normal_worker(item):
        target_image, hostname = item
        return process_boot_existing(hostname, username, password, target_image, command_sections)

    if normal_upgrade_items:
        logging.info("Starting parallel upgrades for %s hosts", len(normal_upgrade_items))
        run_parallel_jobs(normal_upgrade_items, normal_worker, MAX_WORKERS)

    if sftp_hosts:
        sftp_username = input("Enter SFTP username: ").strip()
        sftp_password = getpass.getpass("Enter SFTP password: ")

        def sftp_worker(hostname):
            return process_sftp_host(hostname, username, password, sftp_username, sftp_password, command_sections)

        logging.info("Starting parallel SFTP upgrades for %s hosts", len(sftp_hosts))
        run_parallel_jobs(sftp_hosts, sftp_worker, SFTP_MAX_WORKERS)

    logging.info("Upgrade automation completed")


if __name__ == "__main__":
    main()