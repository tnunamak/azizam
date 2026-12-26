def test_status_capabilities_ignore_node_classes(tmp_path, monkeypatch):
    import status_endpoint as status
    from gateway import workflow_projections as projections
    path = tmp_path/'graph.json'
    path.write_text('{"1":{"class_type":"NovelPictureInput","inputs":{}}}')
    facts = {'supports_i2v':True,'supports_audio':True,'two_stage':False}
    contract = {'bindings': {'graph': {'workflow': str(path)}}, 'annotations': {'azizam.dev/status-capabilities': facts}}
    original = projections.graph_status_capabilities
    assert original(path, {'sample': contract}) == facts
    monkeypatch.setattr(projections, 'graph_status_capabilities', lambda path, contracts: original(path, {'sample':contract}))
    result = status._read_workflow_caps(path)
    assert all(result[k] == v for k,v in facts.items())


def test_release_status_declarations_preserve_graph_promises():
    import json
    from pathlib import Path
    from gateway.discovery import bundled_workflow_manifests
    from gateway.workflow_projections import graph_status_capabilities
    root = Path(__file__).resolve().parents[1]
    contracts = bundled_workflow_manifests()
    checked = 0
    for contract in contracts.values():
        for binding in contract.get('bindings', {}).values():
            if not isinstance(binding, dict) or not binding.get('workflow'):
                continue
            path = root/binding['workflow']
            if not path.is_file():
                continue
            graph = json.loads(path.read_text())
            nodes = [node for node in graph.values() if isinstance(node,dict)]
            old = {
                'supports_i2v':any(node.get('class_type') == 'LoadImage' or 'image_node' in (node.get('_meta') or {}) for node in nodes),
                'supports_audio':any(node.get('class_type') in ('LTXVAudioVAEDecode', 'LTXVAudioVAEEncode') for node in nodes),
                'two_stage':any(node.get('class_type') == 'LTXVCropGuides' for node in nodes),
            }
            facts = graph_status_capabilities(path, contracts)
            if path.name.startswith("video-minimax-h3"):
                old["supports_audio"] = any(node.get("class_type") == "CreateVideo" and node.get("inputs", {}).get("audio") for node in nodes)
            if path.name.startswith("video-ltx-2.5") and path.name != "video-ltx-2.5-long.json":
                samplers = {key for key, node in graph.items() if isinstance(node, dict) and node.get("class_type") == "SamplerCustomAdvanced"}
                old["two_stage"] = len(samplers) == 2
                stages = facts.pop("stages", [])
                assert len(stages) == len(samplers) == 2
                assert {stage["node"] for stage in stages} == samplers
                assert len({stage["name"] for stage in stages}) == 2
            assert facts == old
            checked += 1
    assert checked >= 18

def test_status_stage_projection_counts_each_declared_node_once(tmp_path):
    from gateway.workflow_projections import graph_status_capabilities
    path = tmp_path / "graph.json"
    facts = {"two_stage": True, "stages": [
        {"name": "first", "node": "one"},
        {"name": "first duplicate", "node": "one"},
        {"name": "second", "node": "two"},
    ]}
    contract = {"bindings": {"graph": {"workflow": str(path)}},
                "annotations": {"azizam.dev/status-capabilities": facts}}
    assert graph_status_capabilities(path, {"sample": contract})["stages"] == [
        {"name": "first", "node": "one"}, {"name": "second", "node": "two"}]
