import json
from pathlib import Path
import subprocess

from app.web.api import TASK_CARD_COLORS


def test_picker_palette_matches_api_and_all_calendar_and_day_tones():
    source = Path('app/web/static/app.js').read_text()
    palette = source[source.index('const TASK_COLOR_OPTIONS ='):source.index('function taskCardHtml(')]
    script = palette + '''
console.log(JSON.stringify({
 colors:tColors,
 picker:taskColorPicker('edTColor','orange'),
 tones:[...tColors,null,'pink'].map(card_color=>taskCardColor({card_color}))
}));'''
    result = json.loads(subprocess.check_output(['node', '-e', script], text=True))
    assert set(result['colors']) == set(TASK_CARD_COLORS)
    assert 'Оранжевый' in result['picker'] and 'Бирюзовый' in result['picker']
    assert result['picker'].count('data-color-value=') == len(TASK_CARD_COLORS) + 1
    assert result['picker'].count('task-color-dot') == len(TASK_CARD_COLORS) + 2
    assert 'type="hidden" value="orange"' in result['picker']
    assert 'aria-pressed="true" onclick="selectTaskColor(this)"' in result['picker']
    assert result['tones'][-2:] == ['neutral', 'neutral']
    css = Path('app/web/static/style.css').read_text()
    assert all(f'.task-tone-{color} ' in css for color in TASK_CARD_COLORS)
    assert 'task-tone-${taskCardColor(t)}' in source  # Day and month use the same validated palette.
    assert 'task-tone-${item.tone}' in source  # Week uses that palette too.
    assert 'taskColorPicker("edTColor", t.card_color)' in source
    assert 'taskColorPicker("nwTColor")' in source
