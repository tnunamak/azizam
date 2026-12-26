def test_status_examples_use_selected_catalog():
    import firehose_render
    rows = [{'id':'novel-model','intent':'image.generate'}]
    html = firehose_render._render_quick_test(rows)
    assert 'novel-model' in html
    assert 'krea2-turbo' not in html


def test_status_examples_skip_unavailable_intents():
    import firehose_render
    html = firehose_render._render_quick_test([{"id": "only-chat", "intent": "chat", "input_modalities": ["text"]}])
    assert html.count("<pre") <= 1
    assert "<pre" not in firehose_render._render_quick_test([{"id": "other", "intent": "unmatched"}])
    assert "<pre" in firehose_render._render_quick_test([])
