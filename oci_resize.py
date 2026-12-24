import datetime
import os
import sys
import time
import oci

# ╔══════════════════════════════════════════════════════════════════╗
# ║  Task   : Resize EXISTING VM.Standard.A1.Flex (ARM) instance     ║
# ║  Target : 4 OCPU / 24 GB RAM (default; boot volume untouched)    ║
# ║  Note   : Failed capacity retries do NOT touch or reboot the VM; ║
# ║           OCI reboots a RUNNING VM once when resize succeeds.    ║
# ╚══════════════════════════════════════════════════════════════════╝

# ─── Configuration ───────────────────────────────────────
INSTANCE_ID = ""  # 实例 OCID。优先级：GitHub Secret / 环境变量 OCI_INSTANCE_ID > 这里 > 按 INSTANCE_NAME 查找
INSTANCE_NAME = "arm-server"
TARGET_OCPUS = 4
TARGET_MEMORY_IN_GBS = 24
RETRY_INTERVAL = 90        # 每次重试的间隔（秒）
WORK_REQUEST_TIMEOUT = 1800  # 等待单个异步扩容任务的最长时间（秒）
POLL_INTERVAL = 15         # 轮询实例状态 / Work Request 的间隔（秒）
# ────────────────────────────────────────────────────────

SHAPE = "VM.Standard.A1.Flex"
FATAL_CODES = {
    "LimitExceeded",
    "QuotaExceeded",
    "NotAuthenticated",
    "NotAuthorizedOrNotFound",
    "InvalidParameter",
    "MissingParameter",
    "CannotParseRequest",
}
RETRY_READ = oci.retry.DEFAULT_RETRY_STRATEGY
NO_RETRY = oci.retry.NoneRetryStrategy()

# ─── OCI Authentication ──────────────────────────────────
# [Local]          Read from ~/.oci/config (no ssh_public_key_file needed)
# [GitHub Actions] Auto-created from GitHub Secrets by oci_resize.yml
# ────────────────────────────────────────────────────────
config = oci.config.from_file()
COMPARTMENT_ID = config["tenancy"]
compute = oci.core.ComputeClient(config)
work_requests = oci.work_requests.WorkRequestClient(config)


def log(msg):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


class FatalError(Exception):
    pass


class RetryableError(Exception):
    pass


def find_instance_id():
    env_id = os.environ.get("OCI_INSTANCE_ID", "").strip()
    if env_id:
        return env_id
    if INSTANCE_ID.strip():
        return INSTANCE_ID.strip()

    log(f"未设置 OCI_INSTANCE_ID，正在根区间按名称 {INSTANCE_NAME!r} 查找 {SHAPE} 实例...")
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        COMPARTMENT_ID,
        retry_strategy=RETRY_READ,
    ).data
    a1_instances = [
        inst
        for inst in instances
        if inst.shape == SHAPE
        and inst.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]
    named = [inst for inst in a1_instances if inst.display_name == INSTANCE_NAME]

    if len(named) == 1:
        return named[0].id
    if len(named) > 1:
        raise SystemExit(
            f"🛑 在根区间找到 {len(named)} 台名为 {INSTANCE_NAME!r} 的 {SHAPE} 实例，无法自动区分。"
            "请设置 GitHub Secret OCI_INSTANCE_ID 或在脚本顶部填写 INSTANCE_ID。"
        )
    if len(a1_instances) == 1:
        only = a1_instances[0]
        log(
            f"⚠️ 未找到名为 {INSTANCE_NAME!r} 的实例，但根区间中只有一台 {SHAPE} 实例"
            f"（{only.display_name} / {only.id}），将自动对其扩容。建议显式设置 OCI_INSTANCE_ID。"
        )
        return only.id

    raise SystemExit(
        f"🛑 未能在根区间自动定位要扩容的 {SHAPE} 实例（共找到 {len(a1_instances)} 台未终止的 {SHAPE} 实例，"
        f"且没有名为 {INSTANCE_NAME!r} 的实例）。注意：按名称自动查找仅搜索根区间（tenancy）；"
        "请到 OCI 控制台复制目标实例 OCID，并设置为 GitHub Secret OCI_INSTANCE_ID 或填写到脚本顶部的 INSTANCE_ID。"
    )


def get_instance(iid):
    return compute.get_instance(iid, retry_strategy=RETRY_READ).data


def reached_target(inst):
    sc = inst.shape_config
    return (
        sc is not None
        and sc.ocpus >= TARGET_OCPUS
        and sc.memory_in_gbs >= TARGET_MEMORY_IN_GBS
    )


def describe(inst):
    sc = inst.shape_config
    ocpus = sc.ocpus if sc and sc.ocpus is not None else 0
    mem = sc.memory_in_gbs if sc and sc.memory_in_gbs is not None else 0
    return f"{ocpus:g} OCPU / {mem:g} GB，状态 {inst.lifecycle_state}"


def wait_until_stable(iid):
    deadline = time.monotonic() + WORK_REQUEST_TIMEOUT
    while True:
        inst = get_instance(iid)
        state = inst.lifecycle_state
        if state in ("RUNNING", "STOPPED"):
            return inst
        if state in ("TERMINATED", "TERMINATING"):
            raise FatalError(f"目标实例已处于 {state} 状态，无法扩容。")
        if time.monotonic() >= deadline:
            raise RetryableError(f"等待实例状态稳定超时（当前状态：{state}）。")
        log(f"⏳ 实例当前状态为 {state}，等待 {POLL_INTERVAL} 秒后继续检查...")
        time.sleep(POLL_INTERVAL)


def classify_service_error(e):
    text = f"{e.code or ''} {e.message or ''}".lower()
    if "capacity" in text:
        return "capacity"
    if e.status == 429:
        return "throttled"
    if e.status in (401, 404) or e.code in FATAL_CODES:
        return "fatal"
    return "retry"


def wait_for_work_request(wr_id):
    deadline = time.monotonic() + WORK_REQUEST_TIMEOUT
    while True:
        wr = work_requests.get_work_request(wr_id, retry_strategy=RETRY_READ).data
        status = wr.status
        if status == "SUCCEEDED":
            log(f"✅ Work Request 执行完成（{wr_id}）")
            return
        if status in ("FAILED", "CANCELED"):
            errors = oci.pagination.list_call_get_all_results(
                work_requests.list_work_request_errors,
                wr_id,
                retry_strategy=RETRY_READ,
            ).data
            detail = (
                "; ".join(f"{x.code}: {x.message}" for x in errors)
                or "未返回具体错误信息"
            )
            lower = detail.lower()
            if "capacity" not in lower and any(
                code.lower() in lower for code in FATAL_CODES
            ):
                raise FatalError(f"扩容任务 {status}（不可重试）：{detail}")
            raise RetryableError(f"扩容任务 {status}：{detail}")
        if time.monotonic() >= deadline:
            raise RetryableError(
                f"等待 Work Request 超时（状态：{status}，ID：{wr_id}）。"
            )
        pct = wr.percent_complete or 0
        log(f"⏳ Work Request 状态：{status}（{pct:g}%），{POLL_INTERVAL} 秒后再查...")
        time.sleep(POLL_INTERVAL)


def try_resize(iid):
    resp = compute.update_instance(
        iid,
        oci.core.models.UpdateInstanceDetails(
            shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                ocpus=float(TARGET_OCPUS),
                memory_in_gbs=float(TARGET_MEMORY_IN_GBS),
            )
        ),
        retry_strategy=NO_RETRY,
    )
    wr_id = resp.headers.get("opc-work-request-id") if resp.headers else None
    if wr_id:
        log(f"📨 扩容请求已受理，Work Request ID: {wr_id}，开始等待后台执行结果...")
        wait_for_work_request(wr_id)
    else:
        log(f"📨 扩容请求已受理（未返回 Work Request ID），等待 {POLL_INTERVAL} 秒后校验状态...")
        time.sleep(POLL_INTERVAL)

    inst = wait_until_stable(iid)
    if not reached_target(inst):
        raise RetryableError(
            f"扩容未生效，实例当前仍为 {describe(inst)}"
            f"（目标 {TARGET_OCPUS:g} OCPU / {TARGET_MEMORY_IN_GBS:g} GB），稍后重试。"
        )
    return inst


def main():
    try:
        iid = find_instance_id()
        inst = get_instance(iid)
    except oci.exceptions.ServiceError as e:
        log(f"🛑 初始化失败（HTTP {e.status} / {e.code}）：{e.message}")
        sys.exit(1)

    if inst.shape != SHAPE:
        log(f"🛑 目标实例规格类型为 {inst.shape}，不是 {SHAPE}，脚本停止。")
        sys.exit(1)

    log(f"目标实例：{inst.display_name} ({iid})")
    log(f"当前配置：{describe(inst)}")
    log(f"目标配置：{TARGET_OCPUS:g} OCPU / {TARGET_MEMORY_IN_GBS:g} GB（引导卷不变）")

    if TARGET_OCPUS > 2 or TARGET_MEMORY_IN_GBS > 12:
        log(
            "⚠️ 提示：目标配置超出当前 Always Free Ampere A1 免费额度（2 OCPU / 12 GB）。"
            "PAYG 账号超出部分可能会产生费用；纯免费账号可能会返回 LimitExceeded 并自动停止。"
        )

    attempt = 0
    while True:
        try:
            inst = wait_until_stable(iid)
            if reached_target(inst):
                log(f"✅ 实例已达到目标配置：{describe(inst)}，无需继续扩容。")
                return

            attempt += 1
            log(f"开始第 #{attempt} 次扩容尝试（当前：{describe(inst)}）...")
            updated = try_resize(iid)
            log(f"✅ 扩容成功！最新配置：{describe(updated)}")
            log("ℹ️ 若实例原先处于 RUNNING 状态，OCI 已自动重启一次使新配置生效；可通过 nproc / free -h 确认。")
            return
        except oci.exceptions.ServiceError as e:
            kind = classify_service_error(e)
            if kind == "capacity":
                log("❌ 容量不足 (Out of host capacity)，稍后重试")
            elif kind == "throttled":
                log(f"⚠️ 请求被限流 (429 TooManyRequests)，额外等待 {RETRY_INTERVAL} 秒后重试...")
                time.sleep(RETRY_INTERVAL)
            elif kind == "fatal":
                log(f"🛑 遇到不可重试的 OCI 错误（HTTP {e.status} / {e.code}）：{e.message}")
                sys.exit(1)
            else:
                log(f"❌ OCI API 错误（HTTP {e.status} / {e.code}）：{e.message}，稍后重试")
        except FatalError as e:
            log(f"🛑 {e}")
            sys.exit(1)
        except RetryableError as e:
            log(f"❌ {e}")
        except Exception as e:
            log(f"⚠️ 网络超时或其他异常（{type(e).__name__}: {e}），稍后重试")

        time.sleep(RETRY_INTERVAL)


if __name__ == "__main__":
    main()
