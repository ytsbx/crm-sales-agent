import io
import zipfile
import pytest
from PIL import Image
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.modules.file import storage
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.library.shared_model import Binding, Material, Edition, Category, Share
from app.modules.library.shared import router as library_router
from app.modules.product.model import Product, Sku
from app.modules.user.model import User
from app.modules.bizdoc.model import BizDoc
from conftest import make_user
from test_jst_product_sync import catalog
from test_product_sku_overview import _client


@pytest.mark.anyio
async def test_assets(catalog, tmp_path, monkeypatch):
    db, session = catalog
    for m in (BusinessFile, FileRecord, User, BizDoc, Category, Material, Edition, Binding, Share):
        m.__table__.create(db.get_bind(), checkfirst=True)
    p = Product(name="浴桶", product_category_code="tub")
    db.add(p)
    db.flush()
    db.add_all([Sku(id=i, product_id=p.id, sku_code=f"A{i}", name="蓝色/浴桶") for i in (1,2)])
    db.commit()
    raw = b'\x00\x00\x00\x18ftypisom' + bytes(32)
    async def save(file):
        assert await file.read() == raw
        (tmp_path/'demo.mp4').write_bytes(raw)
        return 'demo.mp4', len(raw), 'abc'
    monkeypatch.setattr(storage, 'save_upload', save)
    monkeypatch.setattr(storage, 'absolute_path', lambda key: tmp_path/key)
    monkeypatch.setattr(storage, 'save_video_cover', lambda key,data: (tmp_path/(key+'.cover.jpg')).write_bytes(data))
    buf = io.BytesIO()
    Image.new('RGB', (80,60)).save(buf,'JPEG')
    files = dict(file=('test.mp4',raw,'video/mp4'),cover=('cover.jpg', buf.getvalue(),'image/jpeg'))
    url = '/product-assets'
    async with _client(session) as client:
        app = client._transport.app
        register_exception_handlers(app)
        perms = {'product:view','file:view'}
        app.dependency_overrides[get_current_user] = lambda: make_user(1, roles=(), permissions=perms)
        data = dict(sku_ids=['1','2','1'], kind='产品展示')
        assert (await client.post(url,files=files,data=data)).status_code == 403
        perms.update({'product:manage','file:manage'})
        assert (await client.post(url,files=files,data=dict(data,sku_ids=['1','99']))).status_code == 422
        assert (await client.post(url,files={'file': ('bad.mp4', b'bad')},data=data)).status_code == 422
        r = await client.post(url,files=files,data=data)
        assert r.status_code == 200, r.text
        fid = r.json()['data']['id']
        assert db.query(FileRecord).count() == 1 and db.query(BusinessFile).count() == 2
        result = (await client.get(url,params={'product_id':p.id,'category':'tub','keyword':'A2','kind':'产品展示'})).json()['data']
        assert result['limit'] == 200 and result['total'] == 1 and len(result['items'][0]['skus']) == 2
        assert {s['product_name'] for s in result['items'][0]['skus']} == {'浴桶'}
        assert (await client.get(url+'?category=none')).json()['data']['total'] == 0
        assert (await client.get(f'{url}/{fid}/cover')).content.startswith(b'\xff\xd8')
        assert (await client.post(url+'/download',json=[fid,99])).status_code == 404
        r = await client.post(url+'/download',json=[fid,fid])
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            assert z.namelist() == [f'A1等2款_蓝色-浴桶_产品展示_{fid}.mp4']
            assert z.read(z.namelist()[0]) == raw
        app.include_router(library_router)
        db.add(Category(id=1, name="安装视频"))
        db.commit()
        async def library_save(file, shared):
            assert shared
            return await save(file)
        monkeypatch.setattr(storage, 'save_upload', library_save)
        form = dict(title="安装示范", category=1, product=p.id, sku=1)
        resp = await client.post('/library/shared/upload', data=form, files={'file':files['file']})
        assert resp.status_code == 200, resp.text
        all_rows = (await client.get(url)).json()['data']
        assert all_rows['total'] == 2
        match = (await client.get(url, params=dict(keyword='A1', product_id=p.id, kind='安装教程'))).json()['data']
        assert match['total'] == 1
        video = match['items'][0]
        assert video['skus'][0]['product_name'] == '浴桶'
        assert video['id'] < 0 and video['skus'][0]['code'] == 'A1'
        assert (await client.get(f"/library/shared/{video['material']}/versions/1")).content == raw
        archive = await client.post(url+'/download',json=[fid,video['id']])
        with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
            assert len(z.namelist()) == 2
        db.query(Binding).update({Binding.sku_id:0})
        db.commit()
        assert (await client.get(url+'?kind=安装教程')).json()['data']['items'][0]['skus'][0]['code'] == '浴桶（整个款式）'
        from app.modules.file import service
        endpoint = url+'/remove'
        batch = dict(confirm=True, items=[dict(id=video['id'], targets=[[p.id,0]]),
                                         dict(id=fid, targets=[[p.id,1]])])
        assert (await client.post(endpoint,json=batch)).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: make_user(1,roles=['admin'])
        assert (await client.post(endpoint,json=dict(batch,confirm=False))).status_code == 422
        assert (await client.post('/library/shared/1/share')).status_code == 200
        assert (await client.post(endpoint,json=batch)).status_code == 409
        assert db.query(Binding).count() == 1 and not db.query(Share).one().revoked
        batch['items'][1]['targets'].append([p.id,2])
        async def usage(*args):
            return service.FileUsage(protected='测试保护')
        monkeypatch.setattr(service,'inspect_file_usage',usage)
        assert (await client.post(endpoint,json=batch)).status_code == 422
        assert db.query(Material).one().deleted_at is None
        assert (await client.post(endpoint,json=dict(confirm=True, items=batch['items'][:1]))).status_code == 200
        assert db.query(Share).one().revoked and db.query(Material).one().deleted_at
        assert not db.query(Binding).count()
        app.dependency_overrides[get_current_user] = lambda: make_user(1, roles=(), permissions=perms)
        assert (await client.get(url)).json()['data']['total'] == 1
        assert (await client.post(url+'/download',json=[video['id']])).status_code == 404
        monkeypatch.setattr(storage, 'save_upload', save)
        for invalid in ('  ', '全部视频类型', '长'*41):
            assert (await client.post(url,files=files,data=dict(data, kind=invalid))).status_code == 422
        assert (await client.post(url,files=files,data=dict(data, kind=' 开箱演示 '))).status_code == 200
        custom = (await client.get(url, params={'kind':'开箱演示'})).json()['data']
        assert custom['total'] == 1 and custom['kinds'].count('开箱演示') == 1
        assert custom['items'][0]['kind'] == '开箱演示'
        assert (await client.get(url, params={'kind':'其他'})).json()['data']['total'] == 0
        app.dependency_overrides[get_current_user] = lambda: make_user(1,roles=['admin'])
        async def free(*args):
            return service.FileUsage()
        monkeypatch.setattr(service,'inspect_file_usage',free)
        removed = []
        monkeypatch.setattr(storage,'delete_object',removed.append)
        batch['items'][0] = dict(id=custom['items'][0]['id'], targets=batch['items'][1]['targets'])
        assert (await client.post(endpoint,json=batch)).status_code == 200
        assert len(removed)==2 and db.query(FileRecord).count()==0 and db.query(BusinessFile).count()==0
        app.dependency_overrides[get_current_user] = lambda: make_user(1, roles=(), permissions=perms)
        perms.remove('product:view')
        assert (await client.get(url)).status_code == 403
        assert (await client.post(url+'/download',json=[fid])).status_code == 403


@pytest.mark.anyio
async def test_video_size_boundaries(catalog, monkeypatch):
    from fastapi import UploadFile
    from app.modules.product import assets
    from app.core.errors import AppError
    from starlette.datastructures import Headers
    db, session = catalog
    p = Product(name='浴桶')
    db.add(p)
    db.flush()
    db.add(Sku(id=1, sku_code='001', product_id=p.id, name='蓝色'))
    db.commit()
    class ReachedStorage(Exception):
        pass

    async def save(file):
        raise ReachedStorage
    monkeypatch.setattr(storage, 'save_upload', save)
    for extra, expected in [(0, ReachedStorage), (1, AppError)]:
        file = UploadFile(io.BytesIO(b'0000ftypisom'), size=200*1024**2+extra, filename='a.mp4',
                          headers=Headers({'content-type':'video/mp4'}))
        with pytest.raises(expected):
            await assets.upload(None, file, [1], '产品展示', None, make_user(1, roles=('admin',)), session)
