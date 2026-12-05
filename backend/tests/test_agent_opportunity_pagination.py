from datetime import UTC,datetime
import pytest
from app.core.errors import AppError
from app.modules.agent import tools
from app.modules.opportunity.model import Opportunity
from test_agent_full_acceptance import full_data,case
from conftest import make_user

@pytest.fixture
def paged_data(full_data):
 raw,s,ctx,q,v=full_data
 for i in range(20):raw.add(Opportunity(title=f'分页商机{i}',customer_id=1,owner_id=1,stage_id=1,status='open'))
 raw.add(Opportunity(title='已删除',customer_id=1,owner_id=1,stage_id=1,status='open',deleted_at=datetime.now(UTC)))
 raw.add(Opportunity(title='成交',customer_id=1,owner_id=1,stage_id=1,status='win'))
 raw.commit();return raw,s,ctx

@pytest.mark.anyio
async def test_all_pages_exact_count_and_no_duplicates(paged_data):
 raw,s,ctx=paged_data
 ids=[]
 for page in range(1,6):
  data=await tools.list_opportunities(ctx,page=page)
  assert data['total']==22 and data['page']==page and data['page_size']==5
  assert data['count']==(5 if page<5 else 2) and data['has_more']==(page<5)
  ids.extend(x['id'] for x in data['opportunities'])
  assert '共 22 个' in data['scope_notes'][0]
 assert len(ids)==len(set(ids))==22 and ids==sorted(ids,reverse=True)
 data=await tools.list_opportunities(ctx,page=6)
 assert data['total']==22 and data['count']==0 and not data['has_more']

@pytest.mark.anyio
async def test_filtered_total_matches_rows_and_scope(paged_data):
 raw,s,ctx=paged_data
 for page in (1,2,3,4):
  data=await tools.list_opportunities(ctx,keyword='分页商机',page=page)
  assert data['total']==20 and data['count']==5
 data=await tools.list_opportunities(ctx,status='win');assert data['total']==data['count']==1
 data=await tools.list_opportunities(ctx,keyword='无匹配');assert data['total']==data['count']==0
 own=tools.ToolContext(s,make_user(1,permissions={'opportunity:view'},data_scope='self'),1)
 data=await tools.list_opportunities(own);assert data['total']==21
 other=tools.ToolContext(s,make_user(2,permissions={'opportunity:view'},data_scope='self'),1)
 data=await tools.list_opportunities(other);assert data['total']==data['count']==1
 assert data['opportunities'][0]['title']=='范围外商机'

@pytest.mark.anyio
@pytest.mark.parametrize('page',[0,-1,True,1.5,'2'])
async def test_invalid_page_rejected(paged_data,page):
 with pytest.raises(AppError):await tools.list_opportunities(paged_data[2],page=page)

@pytest.mark.anyio
async def test_invalid_status_rejected(paged_data):
 with pytest.raises(AppError):await tools.list_opportunities(paged_data[2],status='invented')
