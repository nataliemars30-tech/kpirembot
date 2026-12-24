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


def test_day_prioritises_orders_and_moves_completed_order_down():
    source = Path('app/web/static/app.js').read_text()
    esc = next(line for line in source.splitlines() if line.startswith('function esc('))
    renderer = source[source.index('function dayTaskRows('):source.index('async function refreshDayOrders(')]
    card = source[source.index('function flowwowDayCardHtml('):source.index('function showActionError(')]
    setup = "const state={dayFilter:null}; function taskCardHtml(t){return '<TASK>'+t.title+'</TASK>';} function approvalCard(o){return '<APPROVAL>'+o.client+'</APPROVAL>';}"
    tasks = [dict(id=1, title='Ранняя задача', scheduled_time='09:00', done=False),
             dict(id=2, title='Поздняя задача', scheduled_time='12:00', done=False),
             dict(id=3, title='Задача без времени', scheduled_time='', done=False)]
    orders = [dict(source='flowwow', flowwow_id=1234, client='Покупатель', time='10:00', date='2026-12-20', status='new', flowwow_status_label='Подтверждён')]
    script = esc+'\n'+setup+'\n'+renderer+'\n'+card+'\n'
    script += 'const tasks='+json.dumps(tasks)+'; const orders='+json.dumps(orders)+';'
    script += 'const active=dayTaskRows(tasks,[],false,orders); orders[0].status="done"; const done=dayTaskRows(tasks,[],false,orders); state.dayFilter="open"; const onlyOpen=dayTaskRows(tasks,[],false,orders); console.log(JSON.stringify({active,done,onlyOpen}));'
    result = json.loads(subprocess.check_output(['node','-e',script],text=True))
    assert result['active'].index('data-fworder') < result['active'].index('Ранняя задача') < result['active'].index('Поздняя задача')
    assert result['active'].index('Поздняя задача') < result['active'].index('Задача без времени')
    assert 'Заказы Flowwow</div>' not in result['active']
    assert result['done'].index('Задача без времени') < result['done'].index('Выполнено (1)') < result['done'].index('data-fworder')
    assert '<s>Заказ Flowwow №1234 · Покупатель</s>' in result['done']
    assert 'data-fworder' not in result['onlyOpen']


def test_approval_is_compact_opens_order_and_confirms_separately():
    source = Path('app/web/static/app.js').read_text()
    esc = next(line for line in source.splitlines() if line.startswith('function esc('))
    renderer = source[source.index('function approvalCard('):source.index('async function loadShipments(')]
    order = dict(order_id=19, type='wedding', client='Кузнецова <Наталья>', delivery_date='2026-12-23', assignee=3, done=False)
    helpers = source[source.index('function orderPickup('):source.index('function completedTaskRow(')]
    script = esc + '\nfunction shortDay(){return "23 декабря";}\n' + helpers + renderer
    script += '\nconsole.log(approvalCard(' + json.dumps(order) + '));'
    card = subprocess.check_output(['node', '-e', script], text=True)
    assert 'Согласовать состав · свадебный' in card
    assert 'Кузнецова &lt;Наталья&gt; · выдача 23 декабря' in card
    assert 'data-day-order="19"' in card
    assert 'data-day-order-status="19"' in card and 'data-next-status="confirmed"' in card
    assert 'Подробнее' not in card
    assert 'openEditOrderModal(approval.dataset.approvalOrder)' in source
