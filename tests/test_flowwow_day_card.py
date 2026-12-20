import json
from pathlib import Path
import subprocess


def test_day_order_card_is_an_order_with_safe_text_and_without_task_controls():
    source = Path('app/web/static/app.js').read_text()
    esc = next(line for line in source.splitlines() if line.startswith('function esc('))
    function = source[source.index('function flowwowDayCardHtml('):source.index('function completedTaskRow(')]
    orders = [dict(flowwow_id=1234, client='Анна <script>', time='10:00', end_time='11:00', status='new',
                   flowwow_status_label='Подтверждён', delivery='Курьер', refs=['https://example.com/bouquet.jpg']),
              dict(flowwow_id=5678, client='', time='', status='done', flowwow_status_label='Выполнен', refs=[])]
    script = esc + '\n' + function + '\nconsole.log(JSON.stringify(' + json.dumps(orders) + '.map(flowwowDayCardHtml)));'
    cards = json.loads(subprocess.check_output(['node', '-e', script], text=True))
    assert '10:00–11:00' in cards[0] and 'Заказ Flowwow №1234' in cards[0]
    assert 'Анна &lt;script&gt;' in cards[0] and 'bouquet.jpg' in cards[0]
    assert 'data-fworder="1234"' in cards[0] and 'Подтверждён' in cards[0]
    assert 'Время уточняется' in cards[1] and 'is-done' in cards[1]
    assert all('data-toggle' not in card and 'checkbox' not in card and 'б.' not in card for card in cards)
