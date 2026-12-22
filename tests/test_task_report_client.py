"""Run browser-independent report logic with deterministic image/DOM doubles."""
import json
from pathlib import Path
import subprocess


SOURCE = Path('app/web/static/app.js').read_text()


def run_node(script):
    return json.loads(subprocess.check_output(['node', '-e', script], text=True))


def test_phone_image_is_resized_to_jpeg_and_object_url_is_released():
    prepare = SOURCE[SOURCE.index('async function prepareTaskReport('):SOURCE.index('async function completeTask(')]
    setup = '''
let revoked=0, failed=false, canvas;
const URL={createObjectURL:()=>"blob:photo",revokeObjectURL:()=>revoked++};
class Image {naturalWidth=4032;naturalHeight=3024;async decode(){if(failed)throw Error("decode");}}
const document={createElement:()=>canvas={getContext:()=>({fillRect(){},drawImage(){}}),toBlob:cb=>cb({type:"image/jpeg",size:200000})}};
'''
    result = run_node(setup + prepare + '''
(async()=>{
 const image=await prepareTaskReport({size:4000000,type:"image/heic"});
 const dimensions=[canvas.width,canvas.height];
 failed=true;let error;try{await prepareTaskReport({size:10});}catch(e){error=e.message;}
 console.log(JSON.stringify({image,dimensions,revoked,error}));
})();''')
    assert result['image']['type'] == 'image/jpeg'
    assert result['dimensions'] == [2048, 1536]
    assert result['revoked'] == 2
    assert 'Не удалось подготовить фото' in result['error']


def test_failed_send_keeps_selected_photo_for_retry_and_success_closes_form():
    complete = SOURCE[SOURCE.index('async function completeTask('):SOURCE.index('// ── ВИД: Заказы')]
    save = SOURCE[SOURCE.index('async function saveTask('):SOURCE.index('function refreshDayListOnly(')]
    setup = '''
const pendingTasks=new Set();let fail=true,renders=0,closes=0,pickerClicks=0,sentType;
const input={files:[{name:"photo.heic",size:1000}],click(){pickerClicks++;}};
const choose={},submit={},message={},filename={};
const form={isConnected:true,querySelector:q=>({input,"#taskReportFile":input,"#taskReportChoose":choose,
 "#taskReportFilename":filename,'[role=status]':message,'button[type=submit]':submit}[q])};
const document={getElementById:()=>form,querySelector:()=>null};
const esc=x=>x;const openModal=html=>{if(html.includes('required>'))throw Error("hidden required input");};
const closeModal=()=>closes++;const render=async()=>renders++;
const prepareTaskReport=async()=>({type:"image/jpeg",size:500});
const api=async(path,options)=>{sentType=options.headers['Content-Type'];if(fail)throw Error("Ошибка загрузки");};
const task={id:17,title:"Фото",can_complete:true,require_photo:true};
'''
    result = run_node(setup + save + complete + '''
(async()=>{
 await completeTask(task);choose.onclick();input.onchange();
 await form.onsubmit({preventDefault(){}});
 const first={renders,closes,error:message.textContent,file:input.files[0].name,disabled:submit.disabled};
 fail=false;await form.onsubmit({preventDefault(){}});
 console.log(JSON.stringify({first,renders,closes,pickerClicks,sentType,pending:pendingTasks.size}));
})();''')
    assert result['first'] == dict(renders=0, closes=0, error='Ошибка загрузки', file='photo.heic', disabled=False)
    assert result['renders'] == result['closes'] == result['pickerClicks'] == 1
    assert result['sentType'] == 'image/jpeg'
    assert result['pending'] == 0
