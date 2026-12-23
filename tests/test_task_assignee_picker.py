import json
from pathlib import Path
import subprocess


def test_edit_and_create_have_one_shift_option_and_keep_selected_employee():
    source = Path('app/web/static/app.js').read_text()
    function = source[source.index('function assigneeOptions('):source.index('function taskDuration(')]
    script = '''const ME={id:1,florists:[{id:3,name:'Аня'},{id:4,name:'Кристина'}]};
const esc=s=>s;
''' + function + '''console.log(JSON.stringify(['shift',4,1].map(assigneeOptions)));'''
    values = json.loads(subprocess.check_output(['node','-e',script],text=True))
    assert all(value.count('value="shift"') == 1 for value in values)
    assert 'value="shift" selected' in values[0]
    assert 'value="4" selected' in values[1]
    assert 'value="my" selected' in values[2]
    assert 'assigneeOptions(t.assign_mode === "shift" ? "shift" : t.florist_id)' in source
