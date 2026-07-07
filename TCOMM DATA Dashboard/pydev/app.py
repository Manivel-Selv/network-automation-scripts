from flask import Flask, render_template, request
import paramiko
import socket
import subprocess
import re
import sys
import csv

app = Flask(__name__)

def test_login(ip, username, password, timeout=5):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(ip, username=username, password=password, timeout=timeout, look_for_keys=False, allow_agent=False)
        ssh.close()
        return "Login Success"
    except Exception:
        return "Login Failed"

def nslookup_any(item):
    if re.match(r'^\d{1,3}(\.\d{1,3}){3}$', item.strip()):
        try:
            host, _, _ = socket.gethostbyaddr(item.strip())
            return host
        except Exception:
            return "No PTR/Failed"
    else:
        try:
            return socket.gethostbyname(item.strip())
        except Exception:
            return "Failed"

def ping_host(target, count=1, timeout=1):
    if sys.platform == "win32":
        cmd = ['ping', '-n', str(count), '-w', str(timeout*1000), target]
    else:
        cmd = ['ping', '-c', str(count), '-W', str(timeout), target]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return "Ping Success" if result.returncode == 0 else "Ping Failed"
    except Exception:
        return "Ping Failed"

def traceroute_host(target, max_hops=10):
    if sys.platform == "win32":
        cmd = ['tracert', '-h', str(max_hops), target]
    else:
        cmd = ['traceroute', '-m', str(max_hops), target]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        output = result.stdout.decode(errors='ignore')
        return output.splitlines()[:15]  # Limit lines to avoid huge output
    except Exception:
        return ["Traceroute Failed"]

def check_port(target, port, timeout=2):
    try:
        port = int(port)
        with socket.create_connection((target, port), timeout=timeout):
            return "Port Open"
    except Exception:
        return "Port Closed"

def get_lldp_neighbors(ip, username, password, timeout=5):
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, username=username, password=password, timeout=timeout, look_for_keys=False, allow_agent=False)
        stdin, stdout, stderr = ssh.exec_command("show lldp neighbors")
        output = stdout.read().decode(errors="ignore")
        ssh.close()
        return output if output.strip() else "No output (is LLDP enabled?)"
    except Exception as e:
        return f"Error: {e}"

def get_vsf_status(ip, username, password, timeout=5):
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, username=username, password=password, timeout=timeout, look_for_keys=False, allow_agent=False)
        stdin, stdout, stderr = ssh.exec_command("show vsf")
        output = stdout.read().decode(errors="ignore")
        ssh.close()
        return output if output.strip() else "No output (is VSF enabled?)"
    except Exception as e:
        return f"Error: {e}"

def run_custom_command(ip, username, password, command, timeout=10):
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, username=username, password=password, timeout=timeout, look_for_keys=False, allow_agent=False)
        stdin, stdout, stderr = ssh.exec_command(command)
        output = stdout.read().decode(errors="ignore")
        ssh.close()
        return output if output.strip() else "(No Output)"
    except Exception as e:
        return f"Error: {e}"

@app.route('/', methods=['GET', 'POST'])
def index():
    login_results = []
    nslookup_results = []
    ping_results = []
    traceroute_results = []
    portcheck_results = []
    lldp_results = []
    vsf_results = []
    custom_results = []
    make_model_results = []  # New results list
    selected_tool = request.form.get('selected_tool', 'ssh')

    if request.method == 'POST':
        if selected_tool == 'ssh' and 'login_submit' in request.form:
            device_list = request.form.get('devices', '')
            username = request.form.get('username', '')
            password = request.form.get('password', '')
            devices = [d.strip() for d in device_list.replace(',', '\n').splitlines() if d.strip()]
            for ip in devices:
                status = test_login(ip, username, password)
                login_results.append({'ip': ip, 'status': status})

        elif selected_tool == 'nslookup' and 'nslookup_submit' in request.form:
            host_list = request.form.get('hosts', '')
            hosts = [h.strip() for h in host_list.replace(',', '\n').splitlines() if h.strip()]
            for host in hosts:
                result = nslookup_any(host)
                nslookup_results.append({'input': host, 'result': result})

        elif selected_tool == 'ping' and 'ping_submit' in request.form:
            targets_list = request.form.get('targets', '')
            targets = [t.strip() for t in targets_list.replace(',', '\n').splitlines() if t.strip()]
            for target in targets:
                result = ping_host(target)
                ping_results.append({'target': target, 'result': result})

        elif selected_tool == 'traceroute' and 'traceroute_submit' in request.form:
            trace_targets = request.form.get('trace_targets', '')
            targets = [t.strip() for t in trace_targets.replace(',', '\n').splitlines() if t.strip()]
            for target in targets:
                result = traceroute_host(target)
                traceroute_results.append({'target': target, 'lines': result})

        elif selected_tool == 'portcheck' and 'port_submit' in request.form:
            port_targets = request.form.get('port_targets', '')
            port = request.form.get('port', '')
            targets = [t.strip() for t in port_targets.replace(',', '\n').splitlines() if t.strip()]
            for target in targets:
                result = check_port(target, port)
                portcheck_results.append({'target': f"{target}:{port}", 'result': result})

        elif selected_tool == 'lldp' and 'lldp_submit' in request.form:
            device_list = request.form.get('lldp_devices', '')
            username = request.form.get('lldp_username', '')
            password = request.form.get('lldp_password', '')
            devices = [d.strip() for d in device_list.replace(',', '\n').splitlines() if d.strip()]
            for ip in devices:
                result = get_lldp_neighbors(ip, username, password)
                lldp_results.append({'ip': ip, 'result': result})

        elif selected_tool == 'vsf' and 'vsf_submit' in request.form:
            device_list = request.form.get('vsf_devices', '')
            username = request.form.get('vsf_username', '')
            password = request.form.get('vsf_password', '')
            devices = [d.strip() for d in device_list.replace(',', '\n').splitlines() if d.strip()]
            for ip in devices:
                result = get_vsf_status(ip, username, password)
                vsf_results.append({'ip': ip, 'result': result})

        elif selected_tool == 'custom' and 'custom_submit' in request.form:
            device_list = request.form.get('custom_devices', '')
            username = request.form.get('custom_username', '')
            password = request.form.get('custom_password', '')
            command = request.form.get('custom_command', '')
            devices = [d.strip() for d in device_list.replace(',', '\n').splitlines() if d.strip()]
            for ip in devices:
                result = run_custom_command(ip, username, password, command)
                custom_results.append({'ip': ip, 'output': result})

        elif selected_tool == 'make_model' and 'make_model_submit' in request.form:
            device_list = request.form.get('make_model_devices', '')
            username = request.form.get('make_model_username', '')
            password = request.form.get('make_model_password', '')
            devices = [d.strip() for d in device_list.replace(',', '\n').splitlines() if d.strip()]
            for ip in devices:
                # Try Cisco command
                result = run_custom_command(ip, username, password, "show version")
                if "Invalid input" in result or "Error" in result:
                    # If Cisco command fails, try Aruba command
                    result = run_custom_command(ip, username, password, "show system")
                make_model_results.append({'ip': ip, 'output': result})

    return render_template('index.html',
                           login_results=login_results,
                           nslookup_results=nslookup_results,
                           ping_results=ping_results,
                           traceroute_results=traceroute_results,
                           portcheck_results=portcheck_results,
                           lldp_results=lldp_results,
                           vsf_results=vsf_results,
                           custom_results=custom_results,
                           make_model_results=make_model_results,  # Pass results to template
                           selected_tool=selected_tool)

if __name__ == '__main__':
    app.run(host="0.0.0.0", port=5000, debug=True)