import json
from pathlib import Path
import subprocess


def test_photo_variants_preserve_identity_query_and_other_providers():
    source = Path('app/web/static/app.js').read_text()
    function = source[source.index('function orderPhotoSources('):source.index('function loadOrderPhoto(')]
    urls = [
        'https://flowwow.com/data/flowers/150x150/23/bouquet.jpg?signature=keep',
        'https://cdn.flowwow.com/data/order_pictures/262x262/bouquet.jpg',
        'https://flowwow.com/data/flowers/original.jpg',
        'https://flowwow.com.evil.example/data/flowers/150x150/bouquet.jpg',
        'https://disk.yandex.ru/150x150/bouquet.jpg?token=keep',
        '/static/test-bouquet-1.jpg',
        'data:image/png;base64,abc',
    ]
    script = 'const window={location:{href:"https://ren.example/"}};\n'+function
    script += '\nconsole.log(JSON.stringify('+json.dumps(urls)+'.map(orderPhotoSources)));'
    results = json.loads(subprocess.check_output(['node','-e',script],text=True))
    assert results[0] == [urls[0],
        'https://flowwow.com/data/flowers/23/bouquet.jpg?signature=keep',
        'https://flowwow.com/data/flowers/1000x1000/23/bouquet.jpg?signature=keep',
        'https://flowwow.com/data/flowers/1920x1920/23/bouquet.jpg?signature=keep']
    assert len(results[1]) == 4
    assert results[2:] == [[url] for url in urls[2:]]


def test_photo_load_checks_actual_pixels_and_handles_failed_requests():
    source = Path('app/web/static/app.js').read_text()
    function = source[source.index('function loadOrderPhoto('):source.index('async function openOrderPhoto(')]
    script = '''class Image {
      set src(value) { queueMicrotask(() => {
        if(value === 'full') {this.naturalWidth=1400;this.naturalHeight=1800;this.onload?.();}
        else if(value === 'broken') this.onerror?.();
        else {this.naturalWidth=0;this.naturalHeight=0;this.onload?.();}
      }); }
    }\n''' + function
    script += '\nPromise.all(["full","broken","empty"].map(loadOrderPhoto)).then(rows=>console.log(JSON.stringify(rows)));'
    assert json.loads(subprocess.check_output(['node','-e',script],text=True)) == [
        {'url':'full','width':1400,'height':1800}, None, None]
