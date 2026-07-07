from concurrent.futures import ThreadPoolExecutor, as_completed
from netmiko import ConnectHandler, NetmikoTimeoutException, NetmikoAuthenticationException
import getpass
import time
import os

INVENTORY_FILE = "inventory.txt"
COMMAND_FILE = "commands.txt"
MAX_WORKERS = 10  # lower for reliability

USERNAME = input("Username: ")
PASSWORD = getpass.getpass("Password: ")

def load_inventory(filename):
    with open(filename) as f:
        return [line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")]

def load_commands(filename):
    with open(filename) as f:
        return [line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")]

def configure_device(host, commands):
    device = {
        "device_type": "aruba_os",
        "host": host,
        "username": USERNAME,
        "password": PASSWORD,
    }
    error_keywords = [
        "Invalid input",
        "Unknown command",
        "Unrecognized command",
        "Incomplete input",
        "Ambiguous",
        "Error",
    ]

    os.makedirs("logs", exist_ok=True)
    log_path = os.path.join("logs", f"{host}.log")

    try:
        with ConnectHandler(**device) as conn, open(log_path, "w", encoding="utf-8") as logf:
            conn.read_timeout = 0  # keep reading until output stops

            logf.write("### ENTER CONFIG MODE ###\n")
            out = conn.send_command_timing("configure terminal", strip_command=False, strip_prompt=False)
            logf.write(out + "\n")

            all_ok = True

            for cmd in commands:
                logf.write(f"\n### CMD: {cmd} ###\n")
                out = conn.send_command_timing(cmd, strip_command=False, strip_prompt=False)
                logf.write(out + "\n")

                # Simple error detection
                if any(kw in out for kw in error_keywords):
                    all_ok = False

                time.sleep(0.05)  # let the switch keep up

            logf.write("\n### EXIT CONFIG & SAVE ###\n")
            out = conn.send_command_timing("end", strip_command=False, strip_prompt=False)
            logf.write(out + "\n")
            out = conn.send_command_timing("write memory", strip_command=False, strip_prompt=False)
            logf.write(out + "\n")

        if all_ok:
            return True, ""
        else:
            return False, "One or more commands returned CLI errors (see logs/%s.log)" % host

    except (NetmikoTimeoutException, NetmikoAuthenticationException) as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)


def main():
    devices = load_inventory(INVENTORY_FILE)
    commands = load_commands(COMMAND_FILE)

    failed = []
    status = {}

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(configure_device, host, commands): host for host in devices}
        for future in as_completed(futures):
            host = futures[future]
            ok, err = future.result()
            if ok:
                print(f"{host}: OK")
                status[host] = "OK"
            else:
                print(f"{host}: FAILED: {err}")
                failed.append((host, err))
                status[host] = "NOT OK"

    print("\n=== Device status ===")
    for host in sorted(status):
        print(f"{host} - {status[host]}")

    if failed:
        with open("failed_devices.txt", "w") as f:
            for host, err in failed:
                f.write(f"{host} - NOT OK - {err}\n")


if __name__ == "__main__":
    main()