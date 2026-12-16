#!/usr/bin/env python3
"""一个私有工作目录对应一个 OCI A1 建机任务。"""

import argparse
import base64
import fcntl
import hashlib
import json
import logging
import math
import os
import random
import signal
import stat
import tempfile
import time
import uuid
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace

import oci
import requests
from cryptography.hazmat.primitives.serialization import load_ssh_public_key

STATE = Path("grabber-state.json")
SHAPE = "VM.Standard.A1.Flex"
TAG = "grabber_task"
INVALID, DEADLINE, UNCERTAIN, BUSY = 2, 3, 4, 5


class Stop(Exception):
    def __init__(self, message, code=INVALID):
        super().__init__(message)
        self.code = code


def require(condition, message):
    if not condition:
        raise Stop(message)


def log(message):
    print(message, flush=True)


def private(path):
    """只接受当前用户独占的普通文件。"""
    path = Path(path).expanduser()
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077, "配置、私钥、启动脚本和状态须归当前用户且权限为 600。")
    return path


def save(state):
    """同目录替换并同步目录，写失败时禁止继续提交。"""
    with tempfile.NamedTemporaryFile(dir=".", delete=False, mode="w") as stream:
        temp = Path(stream.name)
        try:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, STATE)
            directory = os.open(".", os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def clients(conf):
    profile = private(conf["config_file_path"])
    config = oci.config.from_file(str(profile), conf["config_profile"])
    private(config["key_file"])
    config["log_requests"] = False
    oci.config.validate_config(config)
    options = dict(timeout=(5, 20), retry_strategy=oci.retry.NoneRetryStrategy())
    return SimpleNamespace(
        tenancy=config["tenancy"], region=config["region"],
        identity=oci.identity.IdentityClient(config, **options),
        compute=oci.core.ComputeClient(config, **options),
        network=oci.core.VirtualNetworkClient(config, **options),
        block=oci.core.BlockstorageClient(config, **options),
        limits=oci.limits.LimitsClient(config, **options),
    )


def rows(method, **kwargs):
    """遍历所有页，包括没有数据但有下一页的响应。"""
    while True:
        response = method(**kwargs)
        yield from response.data
        if not response.next_page:
            return
        kwargs["page"] = response.next_page


def metadata(conf):
    key = conf["ssh_public_key"].strip()
    try:
        if len(key.splitlines()) != 1 or "PRIVATE KEY" in key.upper():
            raise ValueError
        load_ssh_public_key(key.encode())
    except Exception:
        raise Stop("SSH 字段仅接受一行有效的 OpenSSH 公钥。") from None
    result = {"ssh_authorized_keys": " ".join(key.split()[:2])}
    data = conf.get("user_data")
    if conf.get("user_data_file"):
        data = private(conf["user_data_file"]).read_text()
    if data:
        require("PRIVATE KEY" not in data.upper(), "启动数据中疑似含私钥。")
        result["user_data"] = base64.b64encode(data.encode()).decode()
    return result


def number(value):
    require(not isinstance(value, bool) and float(value).is_integer() and float(value) > 0,
            "规格和重试间隔须为正整数。")
    return int(float(value))


def preflight(api, conf, task):
    # 校验主区域、精确 AD 和现有网络，不更改任何网络对象。
    cid = conf["compartment_id"]
    home = [r.region_name for r in rows(api.identity.list_region_subscriptions,
                                       tenancy_id=api.tenancy) if r.is_home_region]
    require(home == [api.region], "必须使用租户主区域。")
    ads = [a.name for a in rows(api.identity.list_availability_domains, compartment_id=cid)]
    short = conf["availability_domain"]
    matches = [a for a in ads if a == short or (short in ("AD-1", "AD-2", "AD-3")
                                               and a.endswith("-" + short))]
    require(len(matches) == 1, "可用域不存在或不唯一。")
    ad = matches[0]
    subnet = api.network.get_subnet(conf["subnet_id"]).data
    public = conf.get("assign_public_ip", False)
    require(type(public) is bool and subnet.lifecycle_state == "AVAILABLE"
            and subnet.availability_domain in (None, ad)
            and (not public or subnet.prohibit_public_ip_on_vnic is False),
            "子网不可用、可用域不符或公网选项冲突。")

    # 使用 OCI 按镜像和 AD 过滤的兼容规格，拒绝不明规格。
    cpu = number(conf.get("ocpus", 1))
    ram = number(conf.get("memory_in_gbs", 6))
    disk = number(conf.get("boot_volume_size_in_gbs", 50))
    require(conf["shape"] == SHAPE and cpu <= ram <= 64 * cpu and disk >= 50,
            "只支持 A1 Flex，内存每核 1–64 GB，启动卷至少 50 GB。")
    image = api.compute.get_image(conf["image_id"]).data
    require(image.lifecycle_state == "AVAILABLE" and disk * 1024 >= image.size_in_mbs
            and any(s.shape == SHAPE for s in rows(api.compute.list_shapes,
                    compartment_id=cid, availability_domain=ad, image_id=image.id)),
            "请检查 ARM 镜像状态、大小及该可用域的 A1 兼容性。")
    for name, need in (("core", cpu), ("memory", ram)):
        available = api.limits.get_resource_availability(
            "compute", f"standard-a1-{name}-count", cid, availability_domain=ad).data.available
        require(available is not None and available >= need, "A1 服务限额不足或无法确认。")

    # 仅计算当前区间可见资源。已停机实例和未挂载卷也计入。
    instances = list(rows(api.compute.list_instances, compartment_id=cid))
    for item in instances:
        require(item.freeform_tags.get(TAG) != task and
                item.display_name != conf["instance_display_name"], "发现同名或同任务实例，请人工核对。")
        if item.lifecycle_state != "TERMINATED" and ".A1." in item.shape:
            cpu += item.shape_config.ocpus
            ram += item.shape_config.memory_in_gbs
    volumes = list(rows(api.block.list_volumes, compartment_id=cid))
    for domain in ads:
        volumes.extend(rows(api.block.list_boot_volumes, compartment_id=cid,
                            availability_domain=domain))
    disk += sum(v.size_in_gbs for v in volumes if v.lifecycle_state != "TERMINATED")
    log(f"公网 IP {'开启' if public else '关闭'}。本区间可见资源加本次申请按 744 小时估算"
        f"共 {cpu * 744:g} OCPU 时、{ram * 744:g} GB 时，卷合计 {disk} GB。")
    log("服务限额充足不代表免费。无法核实全租户月累计、镜像许可和合同，可能计费。")
    require(cpu * 744 <= 1500 and ram * 744 <= 9000 and disk <= 200,
            "超过保守规划上限，请核查现有资源和卷。")
    return ad


def details(conf, ad, task, fd, meta):
    models = oci.core.models
    return models.LaunchInstanceDetails(
        compartment_id=conf["compartment_id"], availability_domain=ad,
        fault_domain=f"FAULT-DOMAIN-{fd}", freeform_tags={TAG: task},
        display_name=conf["instance_display_name"], shape=SHAPE, metadata=meta,
        shape_config=models.LaunchInstanceShapeConfigDetails(
            ocpus=number(conf.get("ocpus", 1)), memory_in_gbs=number(conf.get("memory_in_gbs", 6))),
        source_details=models.InstanceSourceViaImageDetails(
            image_id=conf["image_id"], boot_volume_size_in_gbs=number(conf.get("boot_volume_size_in_gbs", 50))),
        create_vnic_details=models.CreateVnicDetails(
            subnet_id=conf["subnet_id"], assign_public_ip=conf.get("assign_public_ip", False)),
    )


def notify(settings):
    try:
        # 配置格式错误和发送失败都只影响通知。
        if settings.get("enabled") is not True:
            return
        reply = requests.post(f"https://api.telegram.org/bot{settings['bot_token']}/sendMessage",
                              json={"chat_id": settings["chat_id"], "text": "OCI 实例已运行（RUNNING）。"},
                              timeout=8, allow_redirects=False)
        if reply.status_code == 200 and reply.json().get("ok") is True:
            return
    except (Exception, Expired):
        pass
    log("Telegram 通知失败，实例成功状态已保留。")


def reconcile(api, cid, state):
    """未知结果只允许按标签认领唯一实例，空列表也不能证明未受理。"""
    log("正在按任务标签对账。")
    matches = [i.id for i in rows(api.compute.list_instances, compartment_id=cid)
               if i.freeform_tags.get(TAG) == state["task"]]
    if len(matches) != 1:
        raise Stop("结果不确定，未找到唯一实例，请人工核查后再运行。", UNCERTAIN)
    return matches[0]


def wait_running(api, state, instance, telegram):
    require(instance, "缺少实例 ID，请核查。")
    state.update(phase="accepted", instance=instance)
    save(state)
    log("已受理，正在按实例 ID 等待 RUNNING。")
    while True:
        current = api.compute.get_instance(instance).data
        require(current.id == instance, "实例 ID 不一致。")
        if current.lifecycle_state == "RUNNING":
            state["phase"] = "done"
            save(state)
            log("实例已运行。")
            notify(telegram)
            return
        if current.lifecycle_state not in ("PROVISIONING", "STARTING"):
            raise Stop("实例未进入运行状态，请人工核查。", UNCERTAIN)
        time.sleep(15)


def retry_after(headers):
    value = (headers or {}).get("Retry-After", "")
    try:
        return int(value)
    except ValueError:
        try:
            return parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 0


def submit_once(compute, body, token):
    """只在本次创建调用中禁止 HTTP 重定向及 SDK 的响应头解析重试。"""
    # SDK 在每次请求前读取环境变量，异常后还可能更换会话。
    name = "OCI_HEADER_PARSING_ERROR_MAX_RETRIES"
    previous = os.environ.get(name)
    session = compute.base_client.session
    redirects = session.max_redirects
    try:
        os.environ[name] = "0"
        session.max_redirects = 0
        return compute.launch_instance(
            body, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy()).data.id
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous
        # 2.195.0 会把重定向限制复制给替换后的会话。
        compute.base_client.session.max_redirects = redirects


def launch(api, conf, retry, telegram, state, dry):
    meta = metadata(conf)
    low = number(retry.get("min_interval_seconds", 90))
    high = number(retry.get("max_interval_seconds", 120))
    initial = number(retry.get("rate_limit_initial_backoff_seconds", 60))
    maximum = number(retry.get("rate_limit_max_backoff_seconds", 600))
    require(low <= high and initial <= maximum, "重试间隔上下限错误。")
    delay = initial
    fd = state.get("fd", 1)
    token = None
    while True:
        ad = preflight(api, conf, state["task"])
        body = details(conf, ad, state["task"], fd, meta)
        if dry:
            log("只读预检完成，未提交。")
            return
        require(conf.get("accept_billing_risk") is True, "未确认费用风险，禁止提交。")

        # 只有明确被限流且请求完全相同时，才在进程内复用令牌。
        fingerprint = digest(oci.util.to_dict(body))
        now = time.monotonic()
        if not token or state.get("request") != fingerprint or now - issued >= 23 * 3600:
            token, issued = uuid.uuid4().hex, now
        state.update(phase="pending", request=fingerprint, fd=fd)
        save(state)
        log(f"向故障域 {fd} 提交申请。")
        try:
            instance = submit_once(api.compute, body, token)
        except oci.exceptions.ServiceError as error:
            if error.status == 429:
                seconds = max(delay + random.uniform(0, delay * .1), retry_after(error.headers))
                delay = min(maximum, delay * 2)
                log(f"请求受限（429），等待 {seconds:.1f} 秒。")
            elif error.status == 500 and error.message.strip().lower().rstrip(".") in (
                    "out of host capacity", "out of capacity"):
                seconds = random.randint(low, high)
                fd = fd % 3 + 1
                token = None
                delay = initial
                log(f"容量不足，等待 {seconds} 秒后轮换故障域。")
            elif error.status in (400, 401, 403, 404, 405, 413, 422) or error.code in (
                    "QuotaExceeded", "LimitExceeded", "NotAuthorizedOrNotFound"):
                save(dict(state, phase="rejected"))
                raise Stop("请求被拒绝，请核查参数、权限和配额。") from None
            else:
                log("提交超时。" if error.status in (408, 504) else "服务返回未知结果。")
                break
            save(dict(state, phase="retry", fd=fd, retry_at=time.time() + seconds))
            time.sleep(seconds)
            continue
        except Exception as error:
            timeout = isinstance(error, (TimeoutError, requests.Timeout, oci.exceptions.ConnectTimeout))
            log("提交超时。" if timeout or "timed out" in str(error).lower() else "提交结果未知。")
            break
        else:
            if instance:
                return wait_running(api, state, instance, telegram)
            break
    instance = reconcile(api, conf["compartment_id"], state)
    wait_running(api, state, instance, telegram)


def run(dry):
    if os.path.lexists("instance_details.json"):
        raise Stop("检测到旧版建机记录，须先人工核对。", UNCERTAIN)
    state = None
    if os.path.lexists(STATE):
        state = json.loads(private(STATE).read_text())
        require(isinstance(state, dict) and state.get("task"), "状态损坏，禁止提交。")
    if state is not None and state["phase"] == "done" and state["instance"] and not dry:
        log("本任务已成功，跳过创建。")
        return
    config = json.loads(private("config.json").read_text())
    retry = config.get("retry", {})
    hours = float(retry.get("max_duration_hours", 96))
    require(math.isfinite(hours) and hours > 0, "总时限须为正数。")
    signal.setitimer(signal.ITIMER_REAL, hours * 3600)
    conf = config["oci"]
    api = clients(conf)
    cid = conf["compartment_id"]
    scope = digest([api.tenancy, api.region, cid])
    telegram = config.get("telegram", {})
    if state is None:
        state = dict(task=uuid.uuid4().hex, scope=scope)
    else:
        require(state["scope"] == scope, "租户、区域或区间已改变，请核对原任务。")
        if dry:
            log("已有任务记录，只读预检不会恢复或清除任务。")
        else:
            if state["phase"] == "pending":
                return wait_running(api, state, reconcile(api, cid, state), telegram)
            if state["phase"] == "accepted":
                return wait_running(api, state, state["instance"], telegram)
            if state["phase"] == "retry":
                time.sleep(max(0, state["retry_at"] - time.time()))
            else:
                require(state["phase"] == "rejected", "状态异常，禁止提交。")
    launch(api, conf, retry, telegram, state, dry)


class Expired(BaseException):
    """避免被 SDK 或通知中的异常捕获取消时限。"""


def expire(*_):
    raise Expired()


def main(dry=False):
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    signal.signal(signal.SIGALRM, expire)
    directory = os.open(".", os.O_RDONLY)
    try:
        info = os.fstat(directory)
        require(info.st_uid == os.getuid() and not info.st_mode & 0o022,
                "工作目录须归当前用户且禁止其他用户写入。")
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("已有任务正在运行。", BUSY) from None
        run(dry)
        return 0
    except Stop as error:
        log(str(error))
        return error.code
    except Expired:
        log("达到本次运行总时限，已停止。")
        return DEADLINE
    except KeyboardInterrupt:
        log("用户中断。")
        return 130
    except Exception:
        log("配置、状态读写或 OCI 查询失败，请核对文件、权限及服务状态。")
        return UNCERTAIN if os.path.lexists(STATE) else INVALID
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        os.close(directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只读预检")
    raise SystemExit(main(parser.parse_args().dry_run))
