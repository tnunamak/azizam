"""A video's progress phase comes from the engine adapter's data, or from a mark on the graph node itself."""
import asyncio

import yaml

import proxy
from gateway.engine_protocol import description


def _percent_after(graph, events, prompt_id):
    async def run():
        proxy._video_workflows[prompt_id] = graph
        for event in events:
            await proxy._record_event({"type": event[0], "data": {"prompt_id": prompt_id, **event[1]}})
        return dict(proxy._video_progress[prompt_id])
    try:
        return asyncio.run(run())
    finally:
        proxy._video_workflows.pop(prompt_id, None)
        proxy._video_progress.pop(prompt_id, None)


def test_the_release_words_are_the_adapters_and_a_marked_node_needs_none():
    shipped = yaml.safe_load((description.REGISTRY_DIR / "node-graph.yml").read_text(encoding="utf-8"))
    assert shipped["progress_phases"] == {
        "sampling": ["sampler", "ksampler"], "decoding": ["vaedecode", "savevideo", "videocombine", "save_video", "save"]}

    graph = {"1": {"class_type": "Denoise", "_meta": {"azizam_phase": "sampling"}},
             "2": {"class_type": "WriteMovie", "_meta": {"azizam_phase": "decoding"}},
             "3": {"class_type": "KSampler"}, "4": {"class_type": "Unfamiliar"}}
    sampling = _percent_after(graph, [("progress", {"node": "1", "value": 5, "max": 10})], "p-mark")
    assert (sampling["phase"], sampling["percent"]) == ("sampling", 48)
    assert _percent_after(graph, [("executing", {"node": "2"})], "p-decode")["percent"] == 92
    assert _percent_after(graph, [("executing", {"node": "4"})], "p-other")["phase"] == "encoding"
    # Of two running nodes the sampler is shown, whatever its class name's letter case.
    both = {"3": {"state": "running", "value": 1, "max": 10}, "4": {"state": "running", "value": 9, "max": 10}}
    assert _percent_after(graph, [("progress_state", {"nodes": both})], "p-both")["node"] == "3"
