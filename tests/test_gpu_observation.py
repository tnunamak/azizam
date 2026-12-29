"""Observation contracts using representative, anonymized CSV output."""
import pytest
import yaml

from gateway.gpu_observation import load_registry, observe


LINE = "0, device-id, Example device, 1024, 24576, 7, 42, 25.50, 300.0, N/A, 350, 1200, 5000, N/A, 0x00000000, 4, 5, 16, 16"
EXPECTED = {
    "index": 0, "uuid": "device-id", "name": "Example device",
    "memory_used_mb": 1024, "memory_total_mb": 24576,
    "instantaneous_util_pct": 7, "temp_c": 42, "power_draw_w": 25.5,
    "power_limit_w": 300.0, "power_default_limit_w": None, "power_max_limit_w": 350.0,
    "clocks_gr_mhz": 1200, "clocks_mem_mhz": 5000, "fan_speed_pct": None,
    "throttle_reasons_hex": "0x00000000", "pcie_link_gen": 4, "pcie_link_gen_max": 5,
    "pcie_link_width": 16, "pcie_link_width_max": 16,
}


def test_csv_matches_legacy_dict():
    calls = []
    def runner(argv):
        calls.append(argv)
        return 0, LINE, ""
    actual = observe(runner)
    assert actual == [EXPECTED]
    assert {key: type(value) for key, value in actual[0].items()} == {
        key: type(value) for key, value in EXPECTED.items()
    }
    assert calls == [load_registry()["argv"]]


def test_missing_tool():
    def missing(_argv):
        raise FileNotFoundError("missing")
    assert observe(missing) is None
    assert observe(lambda _argv: (127, "", "not found")) is None


def test_failed_or_empty_output():
    assert observe(lambda _argv: (1, LINE, "failed")) is None
    assert observe(lambda _argv: (124, "", "timeout")) is None
    assert observe(lambda _argv: (0, "  \n", "")) is None


def test_short_invalid_and_extra_columns():
    invalid = LINE.replace("0, device-id", "N/A, device-id")
    assert observe(lambda _argv: (0, "short,row\n" + invalid, "")) is None
    assert observe(lambda _argv: (0, invalid + "\n" + LINE + ", ignored", "")) == [EXPECTED]


@pytest.mark.parametrize("unread", [("1024",), ("24576",), ("1024", "24576")])
def test_card_with_unread_memory_stays_on_the_status_page(monkeypatch, unread):
    import firehose_render
    import status_endpoint as status

    line = LINE
    for value in unread:
        line = line.replace(value, "[N/A]")
    second = LINE.replace("0, device-id", "1, other-id")
    monkeypatch.setattr(status, "_run", lambda *args, **kwargs: (0, line + "\n" + second, ""))
    gpus = status._gpus_raw()
    assert [gpu["index"] for gpu in gpus] == [0, 1]
    assert "Memory reading unavailable" in firehose_render._render_gpus(gpus)

    monkeypatch.setattr(status, "_run", lambda *args, **kwargs: (0, "", ""))
    monkeypatch.setattr(status, "_service_pids", lambda *args, **kwargs: {})
    monkeypatch.setattr(status, "_read_gpu_budget", lambda: None)
    attribution = status._vram_attribution(gpus, {})
    assert [bool(card["services"]) for card in attribution["per_gpu"]] == [False, True]
    assert firehose_render._render_vram_attribution(attribution).count("memory reading unavailable") == 1


def test_registry_loads_and_rejects_unknown_type(tmp_path):
    config = load_registry()
    assert len(config["fields"]) == 19
    assert len(config["argv"]) == 3
    config["fields"][0]["type"] = "unknown"
    path = tmp_path / "observation.yml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ValueError, match="observation_field_type_unknown"):
        load_registry(path)


@pytest.mark.parametrize(("devices_present", "runtime_index", "error"), [
    (False, 0, "observation_devices_invalid"),
    (True, 1, "observation_runtime_display_invalid"),
])
def test_display_rejects_empty_devices_and_unknown_runtime_index(
    monkeypatch, devices_present, runtime_index, error,
):
    from gateway import gpu_observation

    devices = [{"index": 0, "order": 0, "label": "Example", "budget_key": "example",
                "roles": [{"label": "Example role", "key": "example"}]}]
    config = {
        "attribution_buckets": {key: key for key in
                                ("unowned", "headroom", "unattributed", "total")},
        "devices": devices if devices_present else [],
        "runtime_display": {"device_index": runtime_index, "device_label": "Device",
                            "python_label": "Python", "runtime_label": "Runtime"},
    }
    monkeypatch.setattr(gpu_observation, "load_registry", lambda path: config)
    with pytest.raises(ValueError, match=f"^{error}$"):
        gpu_observation.display_config()


def test_executable_comes_from_registry(monkeypatch):
    from gateway import gpu_observation

    monkeypatch.setattr(gpu_observation, "load_registry", lambda path: {"argv": ["alternate-probe"]})
    assert gpu_observation.executable() == "alternate-probe"


def test_sampler_pci_query_uses_configured_executable(monkeypatch):
    import metrics_sampler
    from gateway import gpu_observation

    calls = []
    monkeypatch.setattr(gpu_observation, "executable", lambda: "alternate-probe")
    output = (
        "0, 00000000:01:00.0\n"
        "2, 0000:ab:02.0\n"
        "3, 0001:01:00.0\n"
        "bad, 0000:03:00.0\n"
        "4, malformed\n"
        "5, 0000:01:00.0\n"
    )
    def runner(argv):
        calls.append(argv)
        return 0, output, ""
    monkeypatch.setattr(metrics_sampler.status_endpoint, "_run", runner)
    assert metrics_sampler._gpu_index_by_drm_id() == {0x100: 5, 0xab02: 2}
    assert calls == [["alternate-probe", "--query-gpu=index,pci.bus_id", "--format=csv,noheader"]]
    monkeypatch.setattr(metrics_sampler.status_endpoint, "_run", lambda argv: (1, output, "failure"))
    assert metrics_sampler._gpu_index_by_drm_id() == {}


def test_renderer_tooltip_uses_configured_executable(monkeypatch):
    import firehose_render
    from gateway import gpu_observation

    tool = load_registry()["argv"][0]
    expected = (
        '<span class="muted" title="processes hold /dev/nvidia* via DRM '
        "(Xwayland, plasmashell, browsers, etc.) but don't appear in "
        + tool + ' --query-compute-apps because they have no CUDA '
        'context">[graphics + system, no CUDA context]</span>'
    )
    assert firehose_render._vram_row_label({"service": "__unattributed"}) == expected
    monkeypatch.setattr(gpu_observation, "executable", lambda: 'alternate<&"probe')
    assert firehose_render._vram_row_label({"service": "__unattributed"}) == expected.replace(
        tool + " --query-compute-apps", "alternate&lt;&amp;&quot;probe --query-compute-apps"
    )
    assert firehose_render._vram_row_label({"service": "__total"}) == (
        '<b title="GPU memory.used (authoritative)">[total]</b>'
    )


@pytest.mark.parametrize("registry_state", ["missing", "malformed"])
def test_renderer_survives_registry_error(tmp_path, monkeypatch, registry_state):
    import firehose_render
    from gateway import gpu_observation

    path = tmp_path / "observation.yml"
    if registry_state == "malformed":
        path.write_text("argv: [", encoding="utf-8")
    original_load = gpu_observation.load_registry
    def broken_registry(_path):
        return original_load(path)
    monkeypatch.setattr(gpu_observation, "load_registry", broken_registry)
    # Give the label cache a distinct provider, without changing strict observation.
    original_executable = gpu_observation.executable
    monkeypatch.setattr(gpu_observation, "executable", lambda: original_executable())
    payload = {"vram_attribution": {"per_gpu": [{
        "index": 0, "memory_used_mb": 1, "memory_total_mb": 2,
        "services": [{"service": "__unattributed", "used_mb": 1}],
    }]}, firehose_render._GRAPH_WORDS["view_key"]: {
        "device": {"name": "Example device"}, "python_version": "example",
    }}
    for _ in range(2):
        page = firehose_render.render_html(payload)
        assert 'title="GPU memory not attributed to a compute process"' in page
        assert "--query-compute-apps" not in page
        assert "Device name" in page and "Example device" in page
        assert "</html>" in page
    with pytest.raises((OSError, yaml.YAMLError, ValueError)):
        gpu_observation.observe(lambda _argv: (0, "", ""))


def test_renderer_label_cached_by_provider(monkeypatch):
    import firehose_render
    from gateway import gpu_observation

    calls = []
    def label():
        calls.append(True)
        return "configured-probe"
    monkeypatch.setattr(gpu_observation, "executable", label)
    for _ in range(2):
        assert "configured-probe --query-compute-apps" in firehose_render._vram_row_label(
            {"service": "__unattributed"})
    assert calls == [True]
    monkeypatch.setattr(gpu_observation, "executable", lambda: "replacement-probe")
    assert "replacement-probe --query-compute-apps" in firehose_render._vram_row_label(
        {"service": "__unattributed"})


def test_renderer_display_refreshes_after_warm_render(monkeypatch):
    import firehose_render
    from gateway import gpu_observation

    firehose_render._render_budgets({})
    firehose_render._render_graph_view({"device": {}})
    display = {"devices": [{"label": "<card>", "budget_key": "example",
                           "roles": [{"label": "custom", "key": "reserve"}]}],
               "runtime": {"device_label": "Changed device", "python_label": "Interpreter",
                           "runtime_label": "Runtime"}}
    monkeypatch.setattr(gpu_observation, "display_config", lambda: display)
    assert "&lt;card&gt; custom GB</th><td>12" in firehose_render._render_budgets(
        {"example": {"reserve": 12}})
    assert "Changed device name" in firehose_render._render_graph_view({"device": {}})
    display["devices"][0]["label"] = "New card"
    assert "New card custom GB" in firehose_render._render_budgets({})

def _status_budget_fixture(monkeypatch, tmp_path, reversed_indexes=False, amend=None):
    import status_endpoint as status
    from gateway import gpu_observation

    config = load_registry()
    if amend is not None:
        amend(config)
    if reversed_indexes:
        for device in config["devices"]:
            device["index"] = 1 - device["index"]
        config["runtime_display"]["device_index"] = 1
    path = tmp_path / "observation.yml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    original = gpu_observation.display_config
    monkeypatch.setattr(gpu_observation, "display_config", lambda: original(path))
    budget = tmp_path / "budget.sh"
    budget.write_text(
        "GPU_TOTAL_GB=24\nGPU0_DESKTOP=2\nGPU0_TTS=3\n"
        + status._GRAPH_WORDS["gpu_budget_var"] + "=4\n"
        "GPU0_HEADROOM=5\nGPU1_LLM=18\nGPU1_HEADROOM=6\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(status, "_GPU_BUDGET_PATH", budget)
    monkeypatch.setattr(status, "_BUDGET_CACHE", {"ts": 0.0, "data": None})
    monkeypatch.setattr(status, "_get_compute_apps", lambda **kwargs: [])
    monkeypatch.setattr(status, "_service_pids", lambda *args, **kwargs: {})
    return status


def _headroom_rows(status, indexes):
    gpus = [{"index": index, "uuid": str(index), "memory_used_mb": 4096,
             "memory_total_mb": 24576} for index in indexes]
    return status._vram_attribution(gpus)["per_gpu"]


def test_status_budget_and_headroom_shipped_rows(monkeypatch, tmp_path):
    status = _status_budget_fixture(monkeypatch, tmp_path)
    graph_key = status._GRAPH_WORDS["gpu_budget_key"]
    graph_var = status._GRAPH_WORDS["gpu_budget_var"]
    assert status._read_gpu_budget() == {
        "gpu0": {"total_gb": 24, "desktop_gb": 2, "tts_gb": 3,
                 graph_key: 4, "headroom_gb": 5},
        "gpu1": {"total_gb": 24, "llm_gb": 18, "headroom_gb": 6},
        "raw": {"GPU_TOTAL_GB": 24, "GPU0_DESKTOP": 2, "GPU0_TTS": 3,
                graph_var: 4, "GPU0_HEADROOM": 5, "GPU1_LLM": 18, "GPU1_HEADROOM": 6},
    }
    rows = _headroom_rows(status, [0, 1])
    assert [next(row for row in device["services"] if row["service"] == "__headroom")
            for device in rows] == [
        {"service": "__headroom", "used_mb": 20480, "used_gb": 20.0,
         "budget_gb": 5, "pct_of_budget": 400.0, "over_budget": False,
         "headroom_short": False, "spillover": False, "note": "free VRAM (total − used)"},
        {"service": "__headroom", "used_mb": 20480, "used_gb": 20.0,
         "budget_gb": 6, "pct_of_budget": 333.3, "over_budget": False,
         "headroom_short": False, "spillover": False, "note": "free VRAM (total − used)"},
    ]
    assert [device["services"][-1]["budget_gb"] for device in rows] == [24, 24]


def test_status_budget_roles_follow_reversed_indexes(monkeypatch, tmp_path):
    status = _status_budget_fixture(monkeypatch, tmp_path, reversed_indexes=True)
    rows = _headroom_rows(status, [0, 1])
    assert [next(row["budget_gb"] for row in device["services"]
                 if row["service"] == "__headroom") for device in rows] == [6, 5]
    import asyncio
    workloads = asyncio.run(status._gpu_workloads(
        [{"index": 0}, {"index": 1}], {"running": 1, "pending": 2}, []))
    assert [row["active_workload"]["label"] for row in workloads] == ["loaded", "running"]


def test_status_unmapped_device_has_unknown_role_and_no_budget(monkeypatch, tmp_path):
    status = _status_budget_fixture(monkeypatch, tmp_path)
    third = _headroom_rows(status, [0, 1, 2])[2]
    assert third["role"] == "unknown"
    assert all(row["budget_gb"] is None for row in third["services"])
    assert "idle" not in third.values()
    import asyncio
    devices = asyncio.run(status._gpu_workloads([{"index": 2}], {"running": 0}, []))
    assert devices[0]["active_workload"]["label"] == "unknown"


def test_status_role_label_and_bucket_names_follow_registry(monkeypatch, tmp_path):
    import asyncio

    def amend(config):
        config["attribution_buckets"] = {
            "unowned": "unowned-renamed", "headroom": "reserve-renamed",
            "unattributed": "unmeasured-renamed", "total": "sum-renamed",
        }
        for device in config["devices"]:
            if device["workload"] == "slots":
                for role in device["roles"]:
                    if role["key"] == device["workload_role"]:
                        role["label"] = "Renamed workload"

    status = _status_budget_fixture(monkeypatch, tmp_path, amend=amend)
    monkeypatch.setattr(status, "_get_compute_apps", lambda **kwargs: [
        {"pid": 91919, "gpu_uuid": "0", "used_mb": 1024, "process_name": "fixture"},
    ])
    monkeypatch.setattr(status, "_read_proc_comm", lambda pid: "fixture")
    services = _headroom_rows(status, [0])[0]["services"]
    assert [row["service"] for row in services] == [
        "unowned-renamed", "unmeasured-renamed", "reserve-renamed", "sum-renamed",
    ]
    assert services[0]["budget_gb"] == 2
    assert services[0]["top_contributors"] == [
        {"pid": 91919, "used_mb": 1024, "comm": "fixture"},
    ]
    assert services[2]["budget_gb"] == 5
    for slots, used, expected in [
        ([{"is_processing": True}, {}], 0, "Renamed workload: 1 active / 2 slots"),
        (None, 8192, "Renamed workload: GPU residency unknown, 8192 MiB in use on this card"),
        (None, 0, "Renamed workload: GPU residency unknown, 0 MiB in use on this card"),
        (None, None, "Renamed workload: GPU residency unknown, card memory reading unavailable"),
    ]:
        result = asyncio.run(status._gpu_workloads(
            [{"index": 1, "memory_used_mb": used}], None, slots))
        assert result[0]["active_workload"]["detail"] == expected


def test_status_shipped_workload_strings_and_bucket_names(monkeypatch, tmp_path):
    import asyncio

    status = _status_budget_fixture(monkeypatch, tmp_path)
    for slots, used, expected in [
        ([{"is_processing": True}, {}], 0, "LLM: 1 active / 2 slots"),
        (None, 8192, "LLM: GPU residency unknown, 8192 MiB in use on this card"),
        (None, 0, "LLM: GPU residency unknown, 0 MiB in use on this card"),
        (None, None, "LLM: GPU residency unknown, card memory reading unavailable"),
    ]:
        result = asyncio.run(status._gpu_workloads(
            [{"index": 1, "memory_used_mb": used}], None, slots))
        assert result[0]["active_workload"]["detail"] == expected
    assert [row["service"] for row in _headroom_rows(status, [0])[0]["services"]] == [
        "__unattributed", "__headroom", "__total",
    ]


@pytest.mark.parametrize("defect", [
    "missing", "duplicate", "selector", "duplicate-role", "unknown-bucket",
    "queue-selector", "queue-null-selector", "invalid-bucket-value",
    "invalid-buckets-shape", "extra-bucket",
])
def test_registry_rejects_invalid_attribution_bindings(tmp_path, defect):
    from gateway.gpu_observation import display_config

    config = load_registry()
    device = next(row for row in config["devices"] if row["workload"] == "slots")
    code = "observation_attribution_buckets_invalid"
    identity = ["bucket total"]
    if defect == "missing":
        del config["attribution_buckets"]["total"]
    elif defect == "duplicate":
        config["attribution_buckets"]["total"] = config["attribution_buckets"]["headroom"]
        identity.append(config["attribution_buckets"]["headroom"])
    elif defect == "invalid-bucket-value":
        config["attribution_buckets"]["total"] = []
    elif defect == "invalid-buckets-shape":
        config["attribution_buckets"] = []
        identity = ["attribution_buckets", "list"]
    elif defect == "extra-bucket":
        config["attribution_buckets"]["extra"] = "extra-output"
        identity = ["bucket extra"]
    elif defect == "duplicate-role":
        role = device["roles"][0]
        device["roles"].append(dict(role))
        code = "observation_device_role_duplicate"
        identity = [f"device {device['index']}", f"role {role['key']}"]
    elif defect == "unknown-bucket":
        role = device["roles"][0]
        role["bucket"] = "missing-bucket"
        code = "observation_role_bucket_invalid"
        identity = [f"device {device['index']}", f"role {role['key']}",
                    "bucket missing-bucket"]
    else:
        if defect.startswith("queue-"):
            device = next(row for row in config["devices"] if row["workload"] == "queue")
        device["workload_role"] = None if defect == "queue-null-selector" else "missing-role"
        code = "observation_workload_role_invalid"
        identity = [f"device {device['index']}", f"role {device['workload_role']}"]
    path = tmp_path / "invalid-observation.yml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        display_config(path)
    message = str(exc.value)
    assert message.startswith(code + ":")
    assert all(part in message for part in identity)


def test_display_rejects_duplicate_device_budget_key(tmp_path):
    from gateway.gpu_observation import display_config

    config = load_registry()
    first, second = config["devices"][:2]
    second["budget_key"] = first["budget_key"]
    path = tmp_path / "duplicate-device-budget.yml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ValueError, match="^observation_device_budget_key_duplicate:") as exc:
        display_config(path)
    assert f"device {second['index']}" in str(exc.value)
    assert f"budget key {first['budget_key']}" in str(exc.value)


def test_status_budget_reads_exported_and_quoted_values(monkeypatch, tmp_path):
    status = _status_budget_fixture(monkeypatch, tmp_path)
    plain = status._read_gpu_budget()
    path = status._GPU_BUDGET_PATH
    path.write_text("".join(f'export {line.replace("=", chr(61) + chr(34))}"\n' for line in path.read_text().splitlines()))
    monkeypatch.setattr(status, "_BUDGET_CACHE", {"ts": 0.0, "data": None})
    assert 'export GPU_TOTAL_GB="24"' in path.read_text()
    assert status._read_gpu_budget() == plain

def test_status_budget_distinguishes_set_missing_and_zero(monkeypatch, tmp_path):
    status = _status_budget_fixture(monkeypatch, tmp_path)
    status._GPU_BUDGET_PATH.write_text("GPU_TOTAL_GB=24\nGPU0_HEADROOM=0\n", encoding="utf-8")
    monkeypatch.setattr(status, "_BUDGET_CACHE", {"ts": 0.0, "data": None})
    assert status._read_gpu_budget()["gpu0"]["total_gb"] == 24
    assert status._read_gpu_budget()["gpu0"]["headroom_gb"] == 0
    assert status._read_gpu_budget()["gpu1"]["headroom_gb"] is None
    rows = _headroom_rows(status, [0, 1])
    headroom = [next(row for row in device["services"] if row["service"] == "__headroom") for device in rows]
    assert [row["budget_gb"] for row in headroom] == [0, None]
    assert [row["pct_of_budget"] for row in headroom] == [None, None]
