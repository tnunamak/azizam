import pytest
import yaml

from gateway import capability_ids


def test_new_presentation_is_data(tmp_path):
    path = tmp_path / 'words.yml'
    path.write_text(yaml.safe_dump({'presentation': {'tabs': {'new.run': 'image'},
        'category_choices': [{'id': 'new.run', 'label': 'New activity'}],
        'text_image_intents': ['new.run'], 'text_image_task': 'new-task'}}))
    result = capability_ids.load_ui_presentation(path)
    assert result['tabs']['new.run'] == 'image'
    assert result['category_choices'][0]['label'] == 'New activity'
    assert 'new.run' in result['text_image_intents']


def _words(tmp_path, **extra):
    path = tmp_path / 'words.yml'
    path.write_text(yaml.safe_dump({'presentation': {'tabs': {}, 'category_choices': [],
        'text_image_intents': [], 'text_image_task': 'new-task', **extra}}))
    return path


def test_a_link_word_can_stand_for_other_kinds_of_work(tmp_path):
    kinds = {'fragrance': ['scent_blend', 'incense']}
    assert capability_ids.load_ui_presentation(_words(tmp_path, kind_capabilities=kinds))['kind_capabilities'] == kinds


@pytest.mark.parametrize('kinds', [['sfx'], {'audio': 'sfx'}, {'audio': []}, {'audio': [3]}, {3: ['sfx']}])
def test_a_malformed_kind_is_refused(tmp_path, kinds):
    with pytest.raises(ValueError, match='invalid capability kinds'):
        capability_ids.load_ui_presentation(_words(tmp_path, kind_capabilities=kinds))
