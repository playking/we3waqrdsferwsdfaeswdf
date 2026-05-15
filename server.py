from flask import Flask, request, jsonify, send_from_directory, Response
from flask_socketio import SocketIO, emit
import yaml
import os
from pathlib import Path
import json
import subprocess
import threading
import time
import socket 
import requests
from audit import AUDIT_LOG, write_audit_log
from flask import session, redirect, url_for



# Параметры
# ansible_user = "egor"
# ansible_sudo_pswd = "123123"
# ip = ["192.168.1.12"]  # ip = request.remote_addr
# ansible_ip = ",".join(ip) + ","   
git_dir = "/home/egorka/dashboard"
now_clients = 0
act_lock = threading.Lock()
active_tabs = 0
lock = threading.Lock()
clients_tabs = {}
tabs_lock = threading.Lock()

app = Flask(__name__, static_folder='public')
app.secret_key = "super-secret-key"
socketio = SocketIO(app, cors_allowed_origins="*") 

USERNAME = "admin"
PASSWORD = "1234"

CONFIG_PATH = Path('public/config.yml')

def docker_dry_run(project, services):

    config = load_config()

    if project not in config:
        return {"error": "Проект не найден"}, 404

    proj_conf = config[project]
    proj_dir = proj_conf.get("path")
    host = proj_conf.get("host", "localhost")

    if not proj_dir:
        return {"error": "Не указан path"}, 400

    plan = {}

    qweqwe = run_ssh_command(host,"docker info --format '{{.ServerVersion}}'",proj_dir)

    docker_daemon = qweqwe.returncode == 0
    docker_version = qweqwe.stdout.strip() if docker_daemon else "unknown"

    disk_res = run_ssh_command(host,"df -h / | tail -1 | awk '{print $4}'",proj_dir)

    disk_free = disk_res.stdout.strip() if disk_res.returncode == 0 else "unknown"

    cfg_check = run_ssh_command(host,"docker compose config",proj_dir)

    compose_valid = cfg_check.returncode == 0

    depends = {}

    if compose_valid:
        dep_cmd = ("docker compose config --format json")

        dep_res = run_ssh_command(host, dep_cmd, proj_dir)

    try:
        compose_json = json.loads(dep_res.stdout)

        for srv, data in compose_json.get("services", {}).items():
            deps = data.get("depends_on", {})
            depends[srv] = list(deps.keys())

    except Exception as e:
        print("depends parse error:", e)
        depends = {}

    ps_res = run_ssh_command(host,"docker compose ps --format json",proj_dir)

    running_services = []

    if ps_res.returncode == 0 and ps_res.stdout.strip():
        try:
            data = json.loads(ps_res.stdout)
            running_services = [
                s["Service"]
                for s in data
                if s.get("State") == "running"
            ]
        except:
            pass

    for service in services:

        plan_item  = {
            "will_start": True,
            "already_running": False,
            "container_exists": False,
            "image_exists": False,
            "port_conflict": False,
            "dependencies": depends.get(service, []),
            "missing_dependencies": [],
            "restart_policy": "unknown",
            "env_loaded": False
        }

        if service in running_services:
            plan_item ["already_running"] = True
            plan_item ["will_start"] = False

        cid = run_ssh_command(host,f"docker compose ps -q {service}",proj_dir)

        container_id = cid.stdout.strip()

        if container_id:
            plan_item ["container_exists"] = True

            restart_res = run_ssh_command(host,f"docker inspect --format '{{{{.HostConfig.RestartPolicy.Name}}}}' {container_id}")

            if restart_res.returncode == 0:
                plan_item ["restart_policy"] = restart_res.stdout.strip()

        img = run_ssh_command(host,f"docker compose images -q {service}",proj_dir)

        if img.stdout.strip():
            plan_item ["image_exists"] = True

        for dep in plan_item ["dependencies"]:
            if dep not in running_services:
                plan_item ["missing_dependencies"].append(dep)

        port_cmd = (f"docker compose port {service} 2>/dev/null ""| awk -F: '{print $2}'")

        port_res = run_ssh_command(host, port_cmd, proj_dir)

        if port_res.stdout.strip():

            port = port_res.stdout.strip()

            busy = run_ssh_command(host,f"ss -tuln | grep :{port}")

            if busy.stdout.strip():
                plan_item ["port_conflict"] = True

        env_cmd = "test -f .env && echo OK || echo NO"

        env_res = run_ssh_command(host, env_cmd, proj_dir)

        if "OK" in env_res.stdout:
            plan_item ["env_loaded"] = True

        plan[service] = plan_item 

    return {"project": project,"compose_valid": compose_valid,"docker_daemon": docker_daemon,"docker_version": docker_version,"disk_free": disk_free,"services": plan}

@app.route('/api/docker/dry-run/<project>', methods=['POST'])
def api_docker_dry_run(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json()
    services = data.get("services", [])

    result = docker_dry_run(project, services)

    print("\n DOCKER DRY RUN ")
    print(json.dumps(result, indent=2, ensure_ascii=False))

    if isinstance(result, tuple):
        return jsonify(result[0]), result[1]

    return jsonify(result)

@app.route('/api/monitoring/toggle/<project>', methods=['POST'])
def toggle_monitoring(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401

    cfg = load_config()
    if project not in cfg:
        return jsonify({"error": "Проект не найден"}), 404

    data = request.get_json() or {}
    enabled = data.get("enabled")

    if enabled is None:
        return jsonify({"error": "Не указан enabled"}), 400

    if "monitoring" not in cfg[project]:
        cfg[project]["monitoring"] = {}

    cfg[project]["monitoring"]["enabled"] = bool(enabled)

    save_config(cfg)

    if enabled:
        project_cfg = cfg[project]
        proj_dir = project_cfg.get('path')
        host = project_cfg.get('host')

        result = run_ssh_command(host, "docker compose ps --format json", proj_dir)

        running = []

        if result.returncode == 0:
            for line in result.stdout.splitlines():
                try:
                    data = json.loads(line)
                    if data.get("State") == "running":
                        running.append(data.get("Service"))
                except:
                    pass

        socketio.emit('status_update', {
            'project': project,
            'running_services': running,
            'drop_services': []
        })
    # 🔥 если выключили — сразу шлём reset в UI
    if not enabled:
        socketio.emit('status_update', {
            'project': project,
            'running_services': [],
            'drop_services': [],
            'force_off': True
        })

    return jsonify({
        "project": project,
        "monitoring_enabled": enabled
    })

def status_checker():
    cache = {}
    last_check = {}

    while True:
        time.sleep(1)

        if now_clients == 0:
            continue

        with tabs_lock:
            any_active_tab = any(clients_tabs.values())

        if not any_active_tab:
            continue

        config = load_config()
        if not config:
            continue

        now = time.time()

        for project, project_cfg in config.items():

            if project_cfg.get('type') != 'docker':
                continue

            monitoring = project_cfg.get("monitoring", {})

            if not monitoring.get("enabled", False):
                continue

            interval = monitoring.get("interval", 5)

            if project in last_check and now - last_check[project] < interval:
                continue

            last_check[project] = now

            proj_dir = project_cfg.get('path')
            host = project_cfg.get('host')

            if not proj_dir:
                continue

            try:
                result = run_ssh_command(host,"docker compose ps --format json",proj_dir)

                if result.returncode != 0:
                    raise Exception(result.stderr)

                services = []

                for line in result.stdout.splitlines():
                    line = line.strip()

                    if not line or not line.startswith("{"):
                        continue

                    try:
                        services.append(json.loads(line))
                    except Exception as e:
                        print("[PARSE ERROR]", e, "LINE:", line)

                running = []
                exited = []

                for srv in services:
                    name = srv.get("Service")
                    state = srv.get("State")

                    if state == "running":
                        running.append(name)
                    else:
                        exited.append(name)

                new_state = {"running": running,"exited": exited}

                if cache.get(project) != new_state:
                    socketio.emit('status_update', {
                        'project': project,
                        'running_services': running,
                        'drop_services': exited
                    })

                    cache[project] = new_state

            except Exception as e:
                print(f"[MONITOR ERROR] {project}: {e}")


threading.Thread(target=status_checker, daemon=True).start()

def load_config():
    try:
        with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)
    except Exception as e:
        print(f'Error loading config: {e}')
        return None

def docker_service_check(ssh_host, project_dir, service):
    res = {"status": False,"state": "unknown","health": "unknown","msg": "","container_exists": False,"image_exists": False,"restart_policy": "unknown"}

    cid_res = run_ssh_command(ssh_host,f"docker compose ps -q {service}",project_dir)

    cid = cid_res.stdout.strip()

    if not cid:
        res["msg"] = "container not found"
        return res

    res["container_exists"] = True

    insp = run_ssh_command(ssh_host,f"docker inspect {cid}",project_dir)

    if insp.returncode != 0:
        res["msg"] = insp.stderr.strip()
        return res

    try:
        info = json.loads(insp.stdout)[0]
    except Exception as e:
        res["msg"] = f"inspect parse error: {e}"
        return res

    st = info.get("State", {})

    res["state"] = st.get("Status", "unknown")
    res["health"] = st.get("Health", {}).get("Status", "none")
    res["restart_policy"] = (
        info.get("HostConfig", {})
            .get("RestartPolicy", {})
            .get("Name", "unknown")
    )

    img_res = run_ssh_command(
        ssh_host,
        f"docker compose images -q {service}",
        project_dir
    )

    if img_res.stdout.strip():
        res["image_exists"] = True

    is_running = res["state"] == "running"
    is_healthy = res["health"] in ("healthy", "none")

    res["status"] = is_running and is_healthy

    return res

def docker_stats_check_ssh(host, project_dir, services):
    stats = {}

    services_str = " ".join(services)

    cmd = ("docker stats --no-stream ""--format '{{.Name}} {{.CPUPerc}} {{.MemPerc}}' "f"{services_str}")

    res = run_ssh_command(host, cmd, project_dir)

    if res.returncode != 0:
        return {"error": res.stderr}

    for line in res.stdout.strip().splitlines():
        parts = line.split()

        if len(parts) != 3:
            continue

        name, cpu, mem = parts

        stats[name] = {"cpu": float(cpu.replace('%', '')),"mem": float(mem.replace('%', ''))}

    return stats


def check_volumes_access(project_dir, services):
    result = {}

    for svc in services:
        tmp_file = Path(project_dir) / f".tmp_{svc}"

        try:
            tmp_file.write_text("test")
            tmp_file.unlink()

            result[svc] = {"status": True,"msg": "ok" }

        except Exception as e:
            result[svc] = {"status": False,"msg": str(e) }

    return result

def docker_image_version_check(project_dir, services, expected_versions):
    versions_info = {}

    for svc in services:
        try:
            cmd = ['docker', 'compose', 'images', svc]

            proc = subprocess.run(cmd,cwd=project_dir,capture_output=True,text=True,check=True)

            lines = proc.stdout.strip().splitlines()

            if len(lines) < 2:
                actual_ver = 'unknown'
            else:
                parts = lines[1].split()
                actual_ver = parts[1] if len(parts) > 1 else 'unknown'

            expected_ver = expected_versions.get(svc)

            versions_info[svc] = {'actual': actual_ver,'expected': expected_ver,'match': actual_ver == expected_ver}

        except Exception as err:
            versions_info[svc] = {'error': str(err)}

    return versions_info

def check_tcp_port(ip, port, timeout=2):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)

    try:
        sock.connect((ip, int(port)))
        sock.close()
        return {'status': True,'msg': 'port looks open','code': 'TCP OK'}

    except Exception as err:
        return {'status': False,'msg': str(err),'code': 'TCP FAIL'
        }


def check_http_url(url, timeout=3):
    try:
        resp = requests.get(url, timeout=timeout)

        ok = resp.status_code < 400

        return { 'status': ok, 'msg': f'took {resp.elapsed.total_seconds()}s', 'code': resp.status_code}

    except Exception as err:
        return {'status': False,'msg': str(err),'code': 'ERR'}


def service_healthcheck(host, service_conf):

    check_type = service_conf.get('type')
    port = service_conf.get('port')

    if not check_type:
        return {'status': True,'msg': 'no check defined','code': 'SKIP'}

    if check_type == 'tcp':
        return check_tcp_port(host, port)

    elif check_type == 'http':
        path = service_conf.get('path', '/')
        url = f"http://{host}:{port}{path}"

        return check_http_url(url)

    return {'status': True,'msg': f'unknown check type: {check_type}','code': 'SKIP'}

def build_env_vars(project, services):
    cfg = load_config()
    proj = cfg[project]
    deps = proj.get("dependencies", {})

    env = {}

    for svc in services:
        svc_conf = deps.get(svc, {})
        port = svc_conf.get("port")

        if port not in [None, "default", ""]:
            env[f"{svc}_port"] = str(port)

    return env

def check_systemd_service(host, service_name):
    try:
        cmd = [ "ansible", host, "-m", "systemd", "-a", f"name={service_name} state=started", "-u", ansible_user, "--extra-vars", f"ansible_become_pass={ansible_sudo_pswd}", "-o"]

        proc = subprocess.run(cmd,capture_output=True,text=True,timeout=10)

        if proc.returncode == 0 and "SUCCESS" in proc.stdout:
            return { "status": True, "msg": "service is up", "code": "ANSIBLE OK"}

        return { "status": False, "msg": (proc.stdout + proc.stderr).strip(), "code": "ANSIBLE FAIL" }

    except Exception as err:
        return {"status": False,"msg": str(err),"code": "ERROR"}
    
def resolve_service_dependencies(deps, services):
    return services
    
def run_local(cmd, cwd=None, timeout=60):
    return subprocess.run(cmd,cwd=cwd,shell=True,text=True,capture_output=True,timeout=timeout)

def run_ssh_command(host, cmd, workdir=None, timeout=600):
    if host in ["localhost", "127.0.0.1", None]:
        print("TYT")
        full_cmd = cmd
        print(full_cmd)
        return subprocess.run(full_cmd,shell=True,cwd=workdir,capture_output=True,text=True,timeout=timeout)

    ssh_cmd = ["ssh","-o", "BatchMode=yes","-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=3", "-o", "ServerAliveCountMax=1","-i", "/home/egorka/.ssh/id_rsa",host, f"cd {workdir} && {cmd}" if workdir else cmd ]
    print(ssh_cmd)
    return subprocess.run(ssh_cmd,capture_output=True,text=True,timeout=timeout)

def run_services(project, services, backend='docker', action='up'):
    cfg = load_config()
    if project not in cfg:
        return {'error': 'project not found', 'services': []}, 404

    proj_conf = cfg[project]
    deps = proj_conf.get('dependencies', {})
    workdir = proj_conf.get('path', '.')
    hosty = proj_conf.get('host', 'localhost')

    all_services = resolve_service_dependencies(deps, services)

    if backend == 'docker':
        env_vars = []

        for svc in all_services:
            svc_conf = deps.get(svc, {})
            port = svc_conf.get("port")

            if port and port != "default":
                env_name = f"{svc}_port"
                env_vars.append(f"{env_name}={port}")

        env_prefix = " ".join(env_vars)

        if action == 'up':
            cmd = f"{env_prefix} docker compose up -d {' '.join(all_services)}"
        else:
            cmd = f"{env_prefix} docker compose stop {' '.join(all_services)}"

        res = run_ssh_command(hosty, cmd, workdir)

    logs_out = ''

    if backend == 'docker' and action == 'up':
        try:
            logs_cmd = ['docker', 'compose', 'logs'] + all_services
            logs_res = run_ssh_command(hosty, ' '.join(logs_cmd), workdir)
            logs_out = logs_res.stdout
        except Exception as e:
            logs_out = f'wtf logs error: {e}'
    elif backend == 'ansible':
        logf = os.path.join(workdir, f'logs/ansible_{hosty}.log')
        if os.path.exists(logf):
            try:
                with open(logf, 'r', encoding='utf-8') as f:
                    logs_out = f.read()
            except Exception as e:
                logs_out = f'cant read log: {e}'

    return {
        'status': 'ok',
        'project': project,
        'backend': backend,
        'action': action,
        'host': hosty,
        'services': all_services,
        'stdout': res.stdout,
        'logs': logs_out
    }

def ansible_ping(host, user):
    try:
        command = [
            "ansible", "all",
            "-i", f"{host},",
            "-u", user,
            "-m", "ping"
        ]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10
        )

        if result.returncode == 0 and "pong" in result.stdout:
            return {
                "status": True,
                "msg": "ansible ping ok"
            }

        return {
            "status": False,
            "msg": result.stderr or result.stdout
        }

    except Exception as e:
        return {
            "status": False,
            "msg": str(e)
        }


@app.route('/api/ansible/ping/<project>', methods=['GET'])
def ansible_ping_project(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    cfg = load_config()
    if project not in cfg:
        return jsonify({'error': 'Проект не найден'}), 404

    proj_conf = cfg[project]
    hosty = proj_conf.get('host')
    user = proj_conf.get('ssh_user')

    if not hosty:
        return jsonify({'error': 'Host не указан в конфиге'}), 400

    ping_res = ansible_ping(hosty,user)  

    return jsonify({
        "project": project,
        "host": hosty,
        "reachable": ping_res["status"],
        "message": ping_res["msg"]
    })

from collections import defaultdict

@app.route('/metrics', methods=['GET'])
def metrics():
    if not Path(AUDIT_LOG).exists():
        return Response("", mimetype="text/plain")

    total_counter = 0
    status_counter = defaultdict(int)
    project_counter = defaultdict(int)
    action_counter = defaultdict(int)
    service_counter = defaultdict(int)

    try:
        with open(AUDIT_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue

                try:
                    log = json.loads(line)
                except:
                    continue

                total_counter += 1

                project = log.get("project", "unknown")
                action = log.get("action", "unknown")
                status = log.get("status", "unknown")
                services = log.get("services", [])

                status_counter[(project, action, status)] += 1
                project_counter[project] += 1
                action_counter[(project, action)] += 1

                for svc in services:
                    service_counter[(project, svc, status)] += 1

    except Exception as e:
        return Response(f"# error: {e}", mimetype="text/plain")

    out = []

    out.append("# HELP audit_logs_total Total audit log entries")
    out.append("# TYPE audit_logs_total counter")
    out.append(f"audit_logs_total {total_counter}")

    out.append("# HELP audit_logs_status Count by project/action/status")
    out.append("# TYPE audit_logs_status counter")

    for (project, action, status), value in status_counter.items():
        out.append(
            f'audit_logs_status{{project="{project}",action="{action}",status="{status}"}} {value}'
        )

    out.append("# HELP audit_logs_actions Count by project/action")
    out.append("# TYPE audit_logs_actions counter")

    for (project, action), value in action_counter.items():
        out.append(
            f'audit_logs_actions{{project="{project}",action="{action}"}} {value}'
        )

    out.append("# HELP audit_logs_services Count by project/service/status")
    out.append("# TYPE audit_logs_services counter")

    for (project, svc, status), value in service_counter.items():
        out.append(
            f'audit_logs_services{{project="{project}",service="{svc}",status="{status}"}} {value}'
        )

    return Response("\n".join(out), mimetype="text/plain")

@app.route('/api/tests/run/<project>', methods=['POST'])
def run_functional_tests(project):
    cfg = load_config()
    if project not in cfg:
        return jsonify({'error': 'Проект не найден'}), 404

    proj_conf = cfg[project]
    deps = proj_conf.get('dependencies', {})

    hosty = proj_conf.get('host', ip[0] if ip else 'localhost')

    results = {}
    data = request.get_json() or {}
    svc_list = data.get('services', []) 

    for svc_name, svc_data in deps.items():
        if svc_name not in svc_list and not svc_data.get('enabled', True):
            continue

        test_conf = svc_data.get('test')
        if not test_conf:
            results[svc_name] = {'status': 'skipped', 'msg': 'Нет тестов'}
            continue

        ttype = test_conf.get('type')
        porty = test_conf.get('port')

        if ttype == 'http':
            pathy = test_conf.get('path', '/')
            urly = f"http://{hosty}:{porty}{pathy}"
            res = check_http_url(urly)
            results[svc_name] = res

        elif ttype == 'tcp':
            res = check_tcp_port(hosty, porty)
            results[svc_name] = res

        else:
            results[svc_name] = {'status': 'skipped', 'msg': 'Unknown test type'}

    return jsonify({'project': project,'tests': results})

def save_config(cfg):
    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            yaml.dump(cfg, f, allow_unicode=True, sort_keys=False)
        return True
    except Exception as e:
        print(f"[SAVE CONFIG ERROR] {e}")
        return False


@app.route('/api/config', methods=['GET', 'POST'])
def handle_config():
    if request.method == 'GET':
        cfg = load_config()
        if cfg is not None:
            return jsonify(cfg)
        return jsonify({'error': 'Не удалось загрузить конфиг'}), 500

    elif request.method == 'POST':
        new_cfg = request.get_json()
        if new_cfg and save_config(new_cfg):
            return jsonify({'message': 'Конфиг обновлён'})
        return jsonify({'error': 'Конфиг не обновлен'}), 500


@app.route('/')
def index():
    if not session.get('logged_in'):
        return redirect('/login')

    return send_from_directory(app.static_folder, 'index.html')


@app.route('/<path:path>')
def static_files(path):
    return send_from_directory(app.static_folder, path)


@app.route('/api/config/<project_name>', methods=['POST'])
def update_project_config(project_name):
    cfg = load_config()
    if cfg is None:
        return jsonify({'error': 'Ошибка загрузки конфига'}), 500

    new_data = request.get_json()
    if not isinstance(new_data, dict):
        return jsonify({'error': 'Неверный формат данных'}), 400

    cfg[project_name] = new_data

    if save_config(cfg):
        return jsonify({'message': f'Проект "{project_name}" обновлен'})
    else:
        return jsonify({'error': 'Не удалось обновить проект'}), 500


@app.route('/api/docker/run/<project>', methods=['POST'])
def docker_run(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json()
    services = data.get('services', [])
    dry_run = data.get('dry_run', True)

    write_audit_log( project, "docker_run", "info", "Запуск docker", services)

    result = run_services(project, services, backend='docker')

    if isinstance(result, tuple) and len(result) == 2:
        result, status_code = result
    else:
        status_code = 200

    status = "success" if "error" not in result else "error"

    write_audit_log(project,"docker_run",status,result.get("error", "Успешно"),services)

    return jsonify(result), status_code

def normalize_ansible_tests(test_conf):

    tests = []

    if not isinstance(test_conf, dict):
        return tests

    for test_type, params in test_conf.items():
        if isinstance(params, dict):
            item = {"type": test_type}
            item.update(params)
            tests.append(item)

    return tests

@app.route('/api/ansible/check/<project>', methods=['POST'])
def ansible_check_services(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    config = load_config()

    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_conf = config[project]
    host = project_conf.get('host')
    ssh_user = project_conf.get("ssh_user")
    ssh_host = f"{ssh_user}@{host}"
    deps = project_conf.get('dependencies', {})

    data = request.get_json() or {}
    services = data.get('services', list(deps.keys()))

    results = {}
    total_score = 0
    max_score = len(services)

    # ping = run_ssh_command(host, "echo OK")
    # if ping.returncode != 0:
    #     return jsonify({
    #         "status": "CRIT",
    #         "msg": "SSH недоступен",
    #         "health_score": 0
    #     }), 500

    for svc in services:
        conf = deps.get(svc)
        if not conf or not conf.get("enabled", True):
            continue

        raw_test = conf.get("test", {})
        tests = normalize_ansible_tests(raw_test)

        svc_result = {
            "systemd": None,
            "tcp": None,
            "port": None,
            "http": None,
            "custom": None,
            "systemd_details": None,
            "status": "UNKNOWN"
        }

        score = 0
        checks = 0

        for test_conf in tests:
            test_type = test_conf.get("type")

            if not test_type and project_conf.get("type") == "ansible":
                test_type = "systemd"

            if test_type == "systemd":
                checks += 1
                service_name = test_conf.get("service", svc)
                cmd = f"systemctl is-active {service_name}"
                res = run_ssh_command(ssh_host, cmd)
                if res.returncode == 0 and "active" in res.stdout:
                    svc_result["systemd"] = True
                    score += 1
                else:
                    svc_result["systemd"] = False
                svc_result["systemd_details"] = check_systemd_extended(ssh_host, service_name)

            elif test_type == "tcp":
                checks += 1
                port = test_conf.get("port")
                tcp_cmd = f"ss -tuln | grep :{port}"
                tcp_res = run_ssh_command(ssh_host, tcp_cmd)
                if tcp_res.stdout.strip():
                    svc_result["tcp"] = True
                    score += 1
                else:
                    svc_result["tcp"] = False

            elif test_type in ("port", "listen"):
                checks += 1
                port = test_conf.get("port")

                if not port:
                    svc_result["port"] = False
                    continue

                port_cmd = (
                    f"ss -lnt sport = :{port} | awk 'NR>1 {{print $1}}'"
                )

                port_res = run_ssh_command(ssh_host, port_cmd)

                if port_res.returncode == 0 and port_res.stdout.strip():
                    svc_result["port"] = True
                    score += 1
                else:
                    svc_result["port"] = False

            elif test_type == "http":
                checks += 1
                port = test_conf.get("port")
                path = test_conf.get("path", "/")
                scheme = test_conf.get("scheme", "http")
                http_cmd = (
                    f"curl -s -o /dev/null -w '%{{http_code}}' "
                    f"{scheme}://localhost:{port}{path}"
                )
                http_res = run_ssh_command(ssh_host, http_cmd)
                if http_res.stdout.strip() == "200":
                    svc_result["http"] = True
                    score += 1
                else:
                    svc_result["http"] = False
            
            elif test_type == "custom":
                checks += 1

                cmd = test_conf.get("cmd")
                expect = test_conf.get("expect")

                if not cmd:
                    svc_result["custom"] = {
                        "status": False,
                        "msg": "Команда не указана"
                    }
                    continue

                res = run_custom_command(ssh_host, cmd)

                ok = res["returncode"] == 0

                if expect:
                    ok = ok and expect in res["stdout"]

                svc_result["custom"] = {
                    "status": ok,
                    "stdout": res["stdout"],
                    "stderr": res["stderr"],
                    "returncode": res["returncode"]
                }

                if ok:
                    score += 1

        if checks == 0:
            svc_result["status"] = "SKIPPED"
        elif score == checks:
            svc_result["status"] = "OK"
            total_score += 1
        elif score > 0:
            svc_result["status"] = "WARN"
        else:
            svc_result["status"] = "CRIT"

        results[svc] = svc_result

    if total_score == max_score:
        project_status = "OK"
    elif total_score > 0:
        project_status = "WARN"
    else:
        project_status = "CRIT"

    resources = {**get_host_resources(ssh_host), **get_host_resources_extended(ssh_host)}

    return jsonify({
        "project": project,
        "status": project_status,
        "health_score": f"{total_score}/{max_score}",
        "resources": resources,
        "services": results
    })

def get_host_resources(host):

    resources = {
        "cpu_percent": None,
        "mem_total_mb": None,
        "mem_used_mb": None,
        "mem_percent": None
    }

    mem_cmd = "free -m | awk '/Mem:/ {print $2,$3}'"
    mem_res = run_ssh_command(host, mem_cmd)

    if mem_res.returncode == 0:
        try:
            total, used = mem_res.stdout.strip().split()
            total = int(total)
            used = int(used)

            resources["mem_total_mb"] = total
            resources["mem_used_mb"] = used
            resources["mem_percent"] = round((used / total) * 100, 2)
        except:
            pass

    cpu_cmd = "top -bn1 | grep 'Cpu(s)' | awk '{print $2+$4}'"
    cpu_res = run_ssh_command(host, cpu_cmd)

    if cpu_res.returncode == 0:
        try:
            cpu = float(cpu_res.stdout.strip())
            resources["cpu_percent"] = round(cpu, 2)
        except:
            pass

    return resources


def check_systemd_extended(host, service_name):
    fields = ["ActiveState","SubState","UnitFileState","Result","ExecMainStatus","MainPID","Restart","Description",]

    cmd = (
        f"systemctl show {service_name} --no-page "
        + " ".join(f"-p {f}" for f in fields)
    )

    res = run_ssh_command(host, cmd)

    result = {}
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                result[k] = v

    return result

def get_host_resources_extended(host):
    res = {}

    disk = run_ssh_command(host, "df -h / | tail -1 | awk '{print $4}'")
    res["disk_free"] = disk.stdout.strip() if disk.returncode == 0 else "unknown"

    swap = run_ssh_command(host, "free -m | awk '/Swap:/ {print $2,$3}'")
    if swap.returncode == 0:
        total, used = swap.stdout.strip().split()
        res["swap_total_mb"] = int(total)
        res["swap_used_mb"] = int(used)

    load = run_ssh_command(host, "uptime | awk -F'load average:' '{print $2}'")
    res["load_avg"] = load.stdout.strip() if load.returncode == 0 else "unknown"

    os_ver = run_ssh_command(host, "cat /etc/os-release | grep PRETTY_NAME | cut -d'=' -f2")
    res["os_version"] = os_ver.stdout.strip().replace('"','') if os_ver.returncode == 0 else "unknown"

    return res

def run_custom_command(host, cmd):
    res = run_ssh_command(host, cmd)
    return {
        "stdout": res.stdout.strip(),
        "stderr": res.stderr.strip(),
        "returncode": res.returncode
    }
    
@app.route('/api/docker/stop/<project>', methods=['POST'])
def stop_project_services(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    config = load_config()
    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_conf = config[project]
    project_dir = project_conf.get('path')
    host = project_conf.get('host', 'localhost')
    
    if not project_dir:
        return jsonify({'error': 'Путь к проекту не указан в конфиге'}), 400

    if host in ['localhost', '127.0.0.1', None]:
        if not os.path.isdir(project_dir):
            return jsonify({'error': f'Папка {project_dir} не найдена локально'}), 400
    else:
        check_cmd = f"test -d {project_dir} && echo 'exists' || echo 'not_exists'"
        result = run_ssh_command(host, check_cmd)
        if result.returncode != 0 or 'not_exists' in result.stdout:
            return jsonify({'error': f'Папка {project_dir} не найдена на хосте {host}'}), 400

    data = request.get_json()
    services = data.get('services', [])

    write_audit_log(project,"docker_stop","info","Остановка docker сервисов",services)

    result = run_services(project, services, backend='docker', action='stop')

    if isinstance(result, tuple) and len(result) == 2:
        result, status_code = result
    else:
        status_code = 200

    status = "success" if "error" not in result else "error"

    write_audit_log(project,"docker_stop",status,result.get("error", "Успешно"),services)

    return jsonify(result), status_code

@app.route('/api/ansible/run/<project>', methods=['POST'])
def ansible_run_project_services(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401

    client_ip = request.remote_addr
    config = load_config()

    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_cfg = config[project]

    host = project_cfg.get('host')
    ssh_pass = project_cfg.get('ssh_pass')
    user = config[project].get('ssh_user', 'root')
    dir = project_cfg.get('path')

    if not dir or not os.path.isdir(dir):
        return jsonify({'error': 'Папка с playbook.yml не найдена'}), 400

    data = request.get_json()
    services = data.get('services', [])

    if not services:
        return jsonify({'error': 'Не выбрано ни одного сервиса'}), 400

    logs_dir = os.path.join(dir, "logs")
    Path(logs_dir).mkdir(exist_ok=True)
    log_file_path = os.path.join(logs_dir, f"ansible_{client_ip}.log")

    cmd = [
        "ansible-playbook",
        "-i", f"{host},",
        "playbook.yml",
        "-u", user,
        "--extra-vars", f"ansible_become_pass={ssh_pass} ansible_user={user}",
        "--tags", ",".join(services),
        "--become",
        "-v"
    ]

    # 👇 ВАЖНО: буфер лога
    log_buffer = []

    with open(log_file_path, "w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            cmd,
            cwd=dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )

        for line in process.stdout:
            log_buffer.append(line)
            log_file.write(line)
            log_file.flush()

        process.wait()

    full_log = "".join(log_buffer)


    # =========================
    # 🔥 DETECT ANSIBLE ERRORS
    # =========================
    def ansible_failed(log: str) -> bool:
        errors = [
            "ERROR!",
            "FAILED!",
            "UNREACHABLE!",
            "Syntax Error",
            "could not find expected ':'",
            "fatal:",
            "FATAL",
            "FAILED! =>",
        ]
        return any(err in log for err in errors)


    failed_detected = ansible_failed(full_log)

    # ⚠️ ВАЖНО: returncode НЕ достаточно
    success = (process.returncode == 0) and (not failed_detected)


    status_code = 200 if success else 500

    return jsonify({
        "status": "success" if success else "error",
        "message": "Ansible success" if success else "Ansible error",
        "returncode": process.returncode,
        "log_file": log_file_path,
        "services": services,
        "failed_detected": not success
    }), status_code
    
@app.route('/api/audit/logs', methods=['GET'])
def get_audit_logs():
    if not Path(AUDIT_LOG).exists():
        return jsonify({'error': 'Файл журнала не найден'}), 404

    try:
        logs = []
        with open(AUDIT_LOG, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    logs.append(json.loads(line))

        return jsonify(logs)

    except Exception as e:
        return jsonify({'error': f'Ошибка при чтении: {str(e)}'}), 500



# @app.route('/api/ansible/run/<project>', methods=['POST'])
# def ansible_run_project_services(project):

#     config = load_config()

#     if project not in config:
#         return jsonify({'error': 'Проект не найден'}), 404

#     dir = config[project].get('path')
#     if not dir or not os.path.isdir(dir):
#         return jsonify({'error': 'Папка с playbook.yml не найдена'}), 400

#     data = request.get_json()
#     services = data.get('services', [])

#     if not services:
#         return jsonify({'error': 'Не выбрано ни одного сервиса'}), 400

#     logs_dir = os.path.join(dir, "logs")
#     Path(logs_dir).mkdir(exist_ok=True)

#     log_file_path = os.path.join(logs_dir, f"ansible_{ansible_ip}.log")

#     use_local = any(i in ["127.0.0.1", "localhost"] for i in ip)

#     if use_local:
#         command = ["ansible-playbook","-i", "127.0.0.1,","playbook.yml","--connection=local", "-u", ansible_user,"--tags", " ".join(services)]
#     else:
#         command = ["ansible-playbook","-i", ansible_ip,"playbook.yml","-u", ansible_user,"--extra-vars", f"ansible_become_pass={ansible_sudo_pswd}","--tags", ",".join(services),"--become","-v"]

#     try:
#         result = subprocess.run(command,cwd=dir,check=False,  capture_output=True,text=True)

#         with open(log_file_path, 'w') as f:
#             f.write(result.stdout)
#             f.write("\n--------- STDERR =---------------\n")
#             f.write(result.stderr)

#         if result.returncode != 0:
#             return Response(json.dumps({'error': 'Какая-то ошибка, проверьте логи'}, ensure_ascii=False),status=500,mimetype='application/json'
#             )

#         return jsonify({'message': f'{project}: запущены сервисы: {", ".join(services)}'})

#     except Exception as e:1
#         return jsonify({'error': f'ошибка запуска: {str(e)}'}), 500
    
@app.route('/api/ansible/stop/<project>', methods=['POST'])
def ansible_stop_project_services(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    client_ip = request.remote_addr
    config = load_config()

    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_conf = config[project]

    dir = project_conf.get('path')
    if not dir or not os.path.isdir(dir):
        return jsonify({'error': 'Папка с playbook.yml не найдена'}), 400

    host = project_conf.get('host')
    user = project_conf.get('ssh_user', 'root')
    ssh_pass = project_conf.get('ssh_pass', '')

    if not host:
        return jsonify({'error': 'Не указан host в config.yml'}), 400

    data = request.get_json()
    services = data.get('services', [])

    if not services:
        return jsonify({'error': 'Не выбрано ни одного сервиса'}), 400

    logs_dir = os.path.join(dir, "logs")
    Path(logs_dir).mkdir(exist_ok=True)

    log_file_path = os.path.join(logs_dir, f"ansible_{client_ip}.log")

    command = (
        f'ansible-playbook -i "{host}," uninstall.yml '
        f'-u {user} '
        f'--extra-vars "ansible_become_pass={ssh_pass} ansible_user={user}" '
        f'--tags {",".join(services)} '
        f'--become -v 2>&1 | tee {log_file_path}'
    )

    try:
        subprocess.run(command, cwd=dir, check=True, shell=True)
        return jsonify({'message': f'{project}: я все удалил :)'})
    except subprocess.CalledProcessError as e:
        return jsonify({'error': f'Ошибка запуска: {e}'}), 500

def get_image_version_ssh(ssh_host, project_dir, service):

    cid_res = run_ssh_command(ssh_host,f"docker compose ps -q {service}",project_dir)

    cid = cid_res.stdout.strip()
    if not cid:
        return {"error": "container not found"}

    img_res = run_ssh_command(ssh_host,f"docker inspect --format '{{{{.Config.Image}}}}' {cid}",project_dir)

    if img_res.returncode != 0:
        return {"error": img_res.stderr}

    image_full = img_res.stdout.strip()

    if ":" in image_full:
        name, tag = image_full.split(":", 1)
    else:
        name, tag = image_full, "latest"

    return {"image": name,"tag": tag,"full": image_full}

    
# @app.route('/api/docker/status/<project>', methods=['GET'])
# def get_docker_status(project):
#     config = load_config()
#     if project not in config:
#         return jsonify({'error': 'Проект не найден'}), 404

#     dir = config[project].get('path')
#     if not dir or not os.path.isdir(dir):
#         return jsonify({'error': 'Директория с docker-compose не найдена'}), 400

#     try:
#         result = subprocess.run(['docker-compose', 'ps', '--services', '--filter', 'status=running'],cwd=dir,capture_output=True,text=True,check=True)
#         running_services = result.stdout.splitlines()
#         return jsonify({'running_services': running_services})
#     except subprocess.CalledProcessError as e:
#         return jsonify({'error': f'Ошибка при выполнении команды docker-compose: {e.stderr}'}), 500
    

@app.route('/api/docker/logs/<project>', methods=['GET'])
def get_docker_logs(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    config = load_config()
    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_conf = config[project]
    project_dir = project_conf.get('path')
    target_host = project_conf.get('host', 'localhost')

    if not project_dir:
        return jsonify({'error': 'Директория с docker-compose не найдена'}), 400

    cmd = "docker compose logs"

    try:
        result = run_ssh_command(target_host, cmd, workdir=project_dir)
        return result.stdout, 200, {'Content-Type': 'text/plain'}
    except subprocess.CalledProcessError as e:
        return f'Ошибка при получении логов: {e.stderr}', 500
    except subprocess.TimeoutExpired:
        return f'Ошибка: таймаут при подключении к {target_host}', 500

def ansible_dry_run(project, services):

    config = load_config()

    if project not in config:
        return {"error": "Проект не найден"}, 404

    project_conf = config[project]
    host = project_conf.get("host")
    ssh_user = project_conf.get("ssh_user")
    ssh_host = f"{ssh_user}@{host}"
    project_dir = project_conf.get("path")
    playbook = project_conf.get("playbook", "playbook.yml")

    if not host or not project_dir:
        return {"error": "host или path не указаны"}, 400

    inventory = f"{host},"

    plan = {
        "project": project,
        "host": host,
        "playbook": playbook,
        "reachable": True,
        "playbook_valid": False,
        "available_tags": [],
        "services": {},
        "errors": []
    }

    if host not in ["localhost", "127.0.0.1"]:
        disk = run_ssh_command(ssh_host, "df -h /var /tmp")
        plan["prechecks"] = {"disk": disk.stdout.strip() if disk.returncode==0 else disk.stderr.strip()}

        mem = run_ssh_command(ssh_host, "free -m")
        plan["prechecks"]["memory"] = mem.stdout.strip() if mem.returncode==0 else mem.stderr.strip()

        os_info = run_ssh_command(ssh_host, "cat /etc/os-release")
        plan["prechecks"]["os"] = os_info.stdout.strip() if os_info.returncode==0 else os_info.stderr.strip()

        apt_check = run_ssh_command(ssh_host, "which apt")
        docker_check = run_ssh_command(ssh_host, "which docker")
        plan["prechecks"]["apt"] = "found" if apt_check.returncode==0 else "missing"
        plan["prechecks"]["docker"] = "found" if docker_check.returncode==0 else "missing"

    tags_cmd = (f"ansible-playbook {playbook} "f"-i '{inventory}' ""--list-tags")

    tags_res = run_local(tags_cmd, project_dir)

    if tags_res.returncode == 0:
        for line in tags_res.stdout.splitlines():
            if "TASK TAGS:" in line:
                raw = line.split(":", 1)[1].strip().strip("[]")
                plan["available_tags"] = [t.strip() for t in raw.split(",")]
    else:
        plan["errors"].append("Ошибка --list-tags")
        plan["errors"].append(tags_res.stderr.strip())

    syntax_cmd = ( f"ansible-playbook {playbook} " f"-i '{inventory}' " "--syntax-check")

    syntax_res = run_local(syntax_cmd, project_dir)
    plan["playbook_valid"] = syntax_res.returncode == 0

    if not plan["playbook_valid"]:
        plan["errors"].append("Ошибка синтаксиса playbook")
        plan["errors"].append(syntax_res.stderr.strip())
        return plan

    for svc in services:

        svc_plan = {"will_run": False,"tasks": [],"changes_expected": False,"errors": []}

        check_cmd = (f"ansible-playbook {playbook} "f"-i '{inventory}' "f"--tags {svc} ""--check --diff")

        res = run_local(check_cmd, project_dir, timeout=180)

        if res.returncode != 0:
            if not res.stderr.strip():
                svc_plan["will_run"] = True
                svc_plan["changes_expected"] = True
            else:
                svc_plan["errors"].append("Ошибка check-mode")
                svc_plan["errors"].append(res.stderr.strip())
        else:
            svc_plan["will_run"] = True

            for line in res.stdout.splitlines():
                if line.strip().startswith("TASK"):
                    svc_plan["tasks"].append(line.strip())
                if "changed:" in line:
                    svc_plan["changes_expected"] = True

        plan["services"][svc] = svc_plan

    return plan

@app.route('/api/ansible/dry-run/<project>', methods=['POST'])
def api_ansible_dry_run(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    services = data.get("services", [])

    result = ansible_dry_run(project, services)

    print("\n--------- ANSIBLE DRY RUN -----------------------")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    print("---------------------------------------------------------\n")
    if not isinstance(result, tuple):
        ts = time.strftime("%Y%m%d-%H%M%S")
        path = f"/tmp/ansible-dryrun-{project}-{ts}.json"

        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[WARN] Не удалось записать dry-run в файл: {e}")

    if isinstance(result, tuple):
        return jsonify(result[0]), result[1]

    return jsonify(result)

@app.route('/api/ansible/logs/<project>', methods=['GET'])
def get_ansible_logs(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    config = load_config()
    

    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_path = config[project].get('path')
    if not project_path or not os.path.isdir(project_path):
        return jsonify({'error': 'Неверный путь к проекту'}), 400

    client_ip = request.remote_addr
    log_file = os.path.join(project_path, 'logs', f'ansible_{client_ip}.log')

    if not os.path.exists(log_file):
        return jsonify({'error': 'Файл лога не найден'}), 404

    try:
        with open(log_file, 'r', encoding='utf-8') as f:
            log_content = f.read()
        return log_content, 200, {'Content-Type': 'text/plain'}
    except Exception as e:
        return f'Ошибка при чтении файла лога: {str(e)}', 500

@app.route('/api/docker/check/<project>', methods=['POST'])
def docker_check_services_new(project):
    if not require_auth():
        return jsonify({"error": "Unauthorized"}), 401
    config = load_config()
    if project not in config:
        return jsonify({'error': 'Проект не найден'}), 404

    project_conf = config[project]
    project_dir = project_conf.get('path')
    ssh_host = project_conf.get('host', 'localhost')

    if not project_dir:
        return jsonify({'error': 'path не указан в конфиге'}), 400

    service_host = project_conf.get('service_host', ssh_host.split('@')[-1])
    data = request.get_json() or {}
    services = data.get('services', list(project_conf.get('dependencies', {}).keys()))
    results = {}

    for service in services:
        check = docker_service_check(ssh_host, project_dir, service)
        service_conf = project_conf.get('dependencies', {}).get(service, {})
        test_conf = service_conf.get('test', {})

        port_check = {"status": True, "msg": "TCP check skipped", "code": "SKIP"}
        http_check = {"status": True, "msg": "HTTP check skipped", "code": "SKIP"}

        if check["status"] and test_conf:
            if test_conf.get('type') == 'tcp':
                port_check = check_tcp_port(service_host, test_conf.get('port', 0))
            elif test_conf.get('type') == 'http':
                path = test_conf.get('path', '/')
                port = test_conf.get('port', 80)
                url = f"http://{service_host}:{port}{path}"
                http_check = check_http_url(url)

        overall_status = check["status"] and port_check["status"] and http_check["status"]

        results[service] = {
            "status": overall_status,
            "state": check["state"],
            "health": check["health"],
            "msg": check["msg"],
            "tcp": port_check,
            "http": http_check,
            "restart_policy": check["restart_policy"],
            "container_exists": check["container_exists"],
            "image_exists": check["image_exists"]
        }

    containers = get_container_names(
        ssh_host,
        project_dir,
        services
    )

    stats = docker_stats_check_ssh(
        ssh_host,
        project_dir,
        list(filter(None, containers.values()))
    )

    for svc, cont_name in containers.items():
        if svc in results and cont_name in stats:
            results[svc]["stats"] = stats[cont_name]
        else:
            results[svc]["stats"] = {
                "cpu": 0.0,
                "mem": 0.0
            }

    for svc, cont_id in containers.items():
        if svc in results and cont_id in stats:
            results[svc]["stats"] = stats[cont_id]

    volumes = check_volumes_access(project_dir, services)
    for svc, vol in volumes.items():
        if svc in results:
            results[svc]["volume"] = vol

    expected_versions = {
        svc: project_conf.get('dependencies', {}).get(svc, {}).get('expected_version')
        for svc in services
    }
    images = docker_image_version_check(project_dir, services, expected_versions)
    for svc, img in images.items():
        if svc in results:
            img_version = get_image_version_ssh(
                ssh_host,
                project_dir,
                svc
            )

            results[svc]["image_version"] = img_version

    with open("/tmp/docker_check_log.json", "w") as f:
        json.dump({"project": project, "services": results}, f, indent=2)

    return jsonify({"project": project, "services": results})


def get_container_names(ssh_host, project_dir, services):
    result = {}

    for service in services:
        cid = run_ssh_command(
            ssh_host,
            f"docker compose ps -q {service}",
            project_dir
        )

        container_id = cid.stdout.strip()

        if not container_id:
            result[service] = None
            continue

        name_res = run_ssh_command(
            ssh_host,
            f"docker inspect --format '{{{{.Name}}}}' {container_id}",
            project_dir
        )

        if name_res.returncode == 0:
            result[service] = name_res.stdout.strip().replace("/", "")
        else:
            result[service] = None

    return result

def clean_git_url(url):
    if "@" in url and "://" in url:
        protocol, rest = url.split("://", 1)
        host_and_path = rest.split("@", 1)[-1]
        return protocol + "://" + host_and_path
    return url

def git_clone_or_pull(repo_url, token=None, base_dir="/home/egorka/test1111"):

    repo_name = repo_url.split("/")[-1].replace(".git", "")
    repo_path = Path(base_dir) / repo_name
    env = os.environ.copy()
    env["GIT_SSH_COMMAND"] = "ssh -o StrictHostKeyChecking=no"
    clone_url = repo_url
    if token:
        clone_url = repo_url.replace(
            "https://",
            f"https://oauth2:{token}@"
        )
    try:
        if repo_path.exists():
            result = subprocess.run(
                ["git", "fetch", "--all"],
                cwd=repo_path,
                env=env,
                capture_output=True,
                text=True
            )
            result = subprocess.run(
                ["git", "reset", "--hard", "origin/main"],
                cwd=repo_path,
                env=env,
                capture_output=True,
                text=True
            )
        else:
            print(clone_url)
            result = subprocess.run(
                ["git", "clone", clone_url],
                cwd=base_dir,
                capture_output=True,
                text=True,
                env=env
            )
        if result.returncode != 0:
            return {
                "status": False,
                "error": result.stderr.strip()
            }
        return {
            "status": True,
            "path": str(repo_path),
            "stdout": result.stdout.strip()
        }
    except Exception as e:
        return {
            "status": False,
            "error": str(e)
        }

@app.route('/api/git/run/', methods=['POST'])
def git_clone_and_update_config():
    config = load_config()
    data = request.get_json()

    if not data or 'url' not in data:
        return jsonify({'error': 'Не указан URL репозитория'}), 400

    repo_url = data.get("url")
    private = data.get("private", False)
    token = data.get("token")

    if private and not token:
        return jsonify({
            "error": "Token required for private repo"
        }), 400

    result = git_clone_or_pull(
        repo_url,
        token=token if private else None
    )

    if not result["status"]:
        return jsonify({"error": "Git операция не удалась","details": result["error"]}), 500

    repo_path = Path(result["path"])
    repo_name = repo_path.name

    repo_config_path = repo_path / "config.yml"

    if not repo_config_path.exists():
        return jsonify({"message": "Репозиторий склонирован, но config.yml не найден","path": str(repo_path)})

    try:
        with open(repo_config_path, 'r', encoding='utf-8') as f:
            repo_config = yaml.safe_load(f)

        if repo_name not in repo_config:
            repo_config[repo_name] = {}

        repo_config[repo_name]['path'] = str(repo_path)
        repo_config[repo_name]['git_url'] = clean_git_url(repo_url)

        merged_config = {**(config or {}), **repo_config}

        save_config(merged_config)

        return jsonify({"status": "ok","repo": repo_name,"path": str(repo_path)})

    except Exception as e:
        return jsonify({
            "error": "Ошибка обработки config.yml",
            "details": str(e)
        }), 500

    except subprocess.CalledProcessError as e:
        return jsonify({
            'error': 'Ошибка при работе с git',
            'details': str(e)
        }), 500
    except Exception as e:
        return jsonify({
            'error': 'Неизвестная ошибка',
            'details': str(e)
        }), 500
    
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        data = request.get_json()

        if data.get("username") == USERNAME and data.get("password") == PASSWORD:
            session['logged_in'] = True
            return jsonify({"status": "ok"})

        return jsonify({"error": "Неверные данные"}), 401

    return send_from_directory('public', 'login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')

def require_auth():
    if not session.get('logged_in'):
        return False
    return True

@socketio.on('connect')
def handle_connect():
    global now_clients

    with act_lock:
        now_clients += 1

    with tabs_lock:
        clients_tabs[request.sid] = True  
    print(f'Client connected. Active: {now_clients}')

@socketio.on('disconnect')
def handle_disconnect():
    global now_clients

    with act_lock:
        now_clients -= 1

    with tabs_lock:
        clients_tabs.pop(request.sid, None)

    print(f'Client disconnected. Active: {now_clients}')

@socketio.on("tab_active")
def tab_active():
    with tabs_lock:
        clients_tabs[request.sid] = True


@socketio.on("tab_inactive")
def tab_inactive():
    with tabs_lock:
        clients_tabs[request.sid] = False

if __name__ == '__main__':
    os.makedirs('public', exist_ok=True)
    if not CONFIG_PATH.exists():
        default_config = {
            'project1': {
                'dependencies': {
                    'service1': {'enabled': True},
                    'service2': {'enabled': False}
                }
            }
        }
        save_config(default_config)
    
    socketio.run(app, host='0.0.0.0', port=3001, debug=True, allow_unsafe_werkzeug=True)