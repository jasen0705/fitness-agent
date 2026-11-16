"""对话生成独立个人训练候选；本人采用后才建立计划和草稿，不代写实际表现。"""
import json
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field, model_validator

from .chat_threads import context_key, validate_thread
from .context_management import fingerprint
from .db import now
from .domain import make_plan, normalize_draft, persist_plan
from .memory import memory_context
from .models import Draft, StrictModel
from .personal_records import active_body_constraints
from .training_analytics import TrainingWindow, shanghai_today, window_records
from .training_progression import Basis
from .training_sheets import readiness

VERSION = 'personal-training-v3'
TOOLS = frozenset({'get_personal_training_context','propose_personal_training','get_personal_training_proposal'})
Integer = Annotated[int, Field(strict=True)]
Number = Annotated[float, Field(strict=True)]
NOTICE = '独立个人补充，非博主原计划，不证明适用性或实际表现。采用仅建草稿，补齐核对后仍需本人就绪、开始。'
WEIGHT_LABELS = {'total_including_bar':'含杆总重','per_hand':'单只手重量','per_side':'单侧重量','machine_display':'同一器械显示值','added_load':'额外负重'}


class PersonalContextMismatch(ValueError):
    """只提供拟提交方案的精确重查参数，不自动读取、修正或放行候选。"""
    def __init__(self, query):
        """错误参数来自已校验的拟提交方案，不是本人原话或匹配成功的证明。"""
        super().__init__('本轮尚未读取匹配的个人训练依据；先调用get_personal_training_context并收到结果。start_date/end_date须取query的历史核对窗口，不是执行日期；动作及context_version也须匹配。')
        self.query = query


class ExerciseSelector(StrictModel):
    """名称/变式/器械按原记录分别匹配；未知字段不补成与已知相同。"""
    name: str = Field(min_length=1,max_length=150)
    variant: str = Field(default='',max_length=150)
    equipment: str = Field(default='',max_length=150)

    @model_validator(mode='after')
    def meaningful(self):
        """去除首尾空白，不改写动作身份、口径或肌群。"""
        self.name,self.variant,self.equipment=(value.strip() for value in (self.name,self.variant,self.equipment))
        if not self.name:
            raise ValueError('动作名称不能为空')
        return self


class PersonalTrainingContext(StrictModel):
    """同快照读取拟选动作的实际记录及有效约束；不自动上传完整身体档案。"""
    exercises: list[ExerciseSelector] = Field(min_length=1,max_length=20)
    start_date: date = Field(default_factory=lambda:shanghai_today()-timedelta(days=364),
        description='历史起日（含）。最近365天省略两端日期，使用服务端默认；其他窗口按用户要求。')
    end_date: date = Field(default_factory=lambda:shanghai_today(),
        description='历史止日（含），默认今天。候选沿用返回query，不是执行日期。')

    @model_validator(mode='after')
    def window(self):
        """日期有界，查询按动作身份去重排序；计划顺序不影响已经读取的依据。"""
        TrainingWindow(start_date=self.start_date,end_date=self.end_date)
        if self.end_date>shanghai_today():
            raise ValueError('实际记录的截止日期不能在未来')
        identities = {(item.name, item.variant, item.equipment): item for item in self.exercises}
        self.exercises = [identities[key] for key in sorted(identities)]
        return self


class SuggestedExercise(ExerciseSelector):
    """建议参数与实际记录分开，空值保留；首版为平铺动作，不暗造组合或热身。"""
    sets: Integer | None = Field(default=None,ge=1,le=20)
    reps: Integer | None = Field(default=None,ge=1,le=1000)
    weight_kg: Number | None = Field(default=None,ge=0,le=1000,
        description='可原样保留记录中的公斤数值；口径未知不删数值、不猜含义，保存草稿不表示已满足进阶条件。')
    weight_basis: Basis | None = Field(default=None, description='未知时保留null；不能仅凭公斤数推定总重、单侧或器械显示。')
    duration_seconds: Integer | None = Field(default=None,ge=1,le=7200)
    rest_seconds: Integer | None = Field(default=None,ge=0,le=3600)
    rationale: str = Field(default='',max_length=500)

    @model_validator(mode='after')
    def count_or_time(self):
        """计次和计时只能明确选择一种，不能把未知次数与时长互相换算。"""
        if self.reps is not None and self.duration_seconds is not None:
            raise ValueError('同一动作请明确计次或计时，不同时设置')
        return self


class PersonalTrainingPlan(StrictModel):
    """个人建议的可审查内容，不接受视频证据、机器审核或实际完成状态。"""
    title: str = Field(min_length=1,max_length=150)
    items: list[SuggestedExercise] = Field(min_length=1,max_length=20)

    @model_validator(mode='after')
    def bounded(self):
        """限制一次草稿的渲染与写入量；不是个人训练量建议。"""
        self.title=self.title.strip()
        if not self.title or sum(item.sets or 0 for item in self.items)>100:
            raise ValueError('请填写标题，单张草稿最多100组')
        return self


class PersonalTrainingProposal(StrictModel):
    """候选必须绑定刚读取的实际窗口、约束版本与本人本轮原话。"""
    plan: PersonalTrainingPlan
    start_date: date = Field(description='实际历史核对窗口的起日，逐字取本轮get_personal_training_context返回的query.start_date；不是计划执行日期。')
    end_date: date = Field(description='实际历史核对窗口的止日，逐字取本轮get_personal_training_context返回的query.end_date；不是计划执行日期。')
    context_version: str = Field(min_length=64,max_length=64)
    source_quote: str = Field(min_length=1,max_length=2000,
        description='本轮用户原话中的连续片段；不拼接、不加省略号，不使用委派改写。可直接摘取一句完整原话。')
    reason: str = Field(min_length=1,max_length=600)
    fallback: str = Field(default='',max_length=1000)
    based_on: str | None = Field(default=None,min_length=1,max_length=128,
        description='续改须填写刚读取的本主题有效候选id；没有待确认前继时省略或填null，不能填空字符串。')


class ProposalRead(StrictModel):
    """不提供编号时读取当前主题最新候选；Agent不能跨主题恢复它。"""
    id: str | None = Field(default=None,min_length=1,max_length=128)


def scope_key(body):
    """头指针绑定真实用户主题，活动训练请沿用现场调整而不是另起训练。"""
    if body.session_id:
        raise HTTPException(409,'当前训练中请调整剩余组；新个人方案请在普通话题准备')
    return fingerprint(list(context_key(None,body.thread_id)))


def context_at(db, conn, body, query):
    """严格匹配与同名身份待核对分开；两类全部原始行参与版本，展示均有界。"""
    query=PersonalTrainingContext.model_validate(query)
    validate_thread(db,None,body.thread_id)
    rows=window_records(db,TrainingWindow(start_date=query.start_date,end_date=query.end_date),connection=conn)
    summaries,matched=[],{}
    for item in query.exercises:
        selected=[row for row in rows if row['exercise']==item.name
            and (not item.variant or row.get('variant')==item.variant)
            and (not item.equipment or row.get('equipment')==item.equipment)]
        unresolved=[row for row in rows if row['exercise']==item.name
            and any(getattr(item,field) and not row.get(field) for field in ('variant','equipment'))
            and all(not getattr(item,field) or not row.get(field) or row[field]==getattr(item,field)
                for field in ('variant','equipment'))]
        for row in [*selected,*unresolved]:
            matched[row['origin'],row['id']]=row
        summaries.append({**item.model_dump(),'recorded_sets':len(selected),'recent_actuals':sorted(selected,
            key=lambda row:(row['date'],row['session_id'],row['id']),reverse=True)[:6],
            'unresolved_recorded_sets':len(unresolved),'unresolved_actuals':sorted(unresolved,
                key=lambda row:(row['date'],row['session_id'],row['id']),reverse=True)[:3],
            'unresolved_omitted':max(0,len(unresolved)-3),
            'notice':'明细上限：严格6组、待核对3组；unresolved只计同名身份缺失，0不代表其他身份或相近名称无记录；非进阶资格。'})
    if len(matched)>50000:
        raise HTTPException(413,'相关实际行超过五万，请缩小核对窗口')
    identities={row['id'] for row in matched.values()}|{row['session_id'] for row in matched.values()}
    raw=[tuple(row) for row in conn.execute("SELECT kind,id,data FROM entities WHERE kind IN "
        "('sets','external_sets','sessions','external_sessions','session_plans') AND id IN (SELECT value FROM json_each(?)) ORDER BY kind,id",
        (json.dumps(sorted(identities)),))] if identities else []
    memories=memory_context(db,body,connection=conn)
    body_constraints=active_body_constraints(db,connection=conn)
    if memories.get('memory_coverage',{}).get('truncated') or body_constraints.get('truncated'):
        raise HTTPException(409,'有效约束超过已覆盖范围，请先整理安排用途或缩小有效约束，不能假称已经全部核对')
    profile=db.read(conn,'profile','me') or {}
    basis={'version':VERSION,'date':shanghai_today().isoformat(),'query':query.model_dump(mode='json'),
        'actuals':raw,'memories':memories,'body':body_constraints,'profile':profile}
    return {'context_version':fingerprint(basis),'query':query.model_dump(mode='json'),
        'window_days':(query.end_date-query.start_date).days+1,'history':summaries,
        **memories,'body':body_constraints,'profile_available_fields':sorted(profile),'notice':NOTICE}


def get_context(db, body, args):
    """同一只读快照合并相关实际、有效约束及本主题最新候选，不产生卡片或业务写入。"""
    head_id = scope_key(body)
    with db.connect() as conn:
        conn.execute('BEGIN')
        result = context_at(db,conn,body,args)
        head = db.read(conn, 'personal_training_heads', head_id)
        result['current_proposal'] = (personal_proposal_for_model(proposal_at(db,conn,head['id'],body))
            if head else {'status': 'none'})
        return result


def context_for_model(context):
    """保留匹配依据、原值和版本，省去逐组重复标题等展示字段，权威结果不改写。"""
    result = deepcopy(context)
    fields = {'id', 'session_id', 'date', 'variant', 'equipment', 'origin', 'kind',
              'weight_kg', 'reps', 'duration_seconds', 'weight_basis', 'original_weight',
              'original_unit', 'source_row', 'revision'}
    for item in result.get('history', []):
        for key in ('recent_actuals', 'unresolved_actuals'):
            if key in item:
                item[key] = [{field: row[field] for field in fields if field in row} for row in item[key]]
    return result


def query_for(args):
    """建议参数不冒充实际；核对查询仅由动作身份与明确日期窗口组成。"""
    return PersonalTrainingContext(exercises=[ExerciseSelector.model_validate(item.model_dump(include={'name','variant','equipment'}))
        for item in args.plan.items],start_date=args.start_date,end_date=args.end_date)


def proposal_at(db, conn, identity, body=None):
    """派生当前资格，旧建议保留可追溯；本人API可查看自己库中的卡，模型限本主题。"""
    row=db.read(conn,'personal_training_proposals',identity)
    if not row:
        raise HTTPException(404,'个人训练候选不存在')
    if body is not None and row['head_id']!=scope_key(body):
        raise HTTPException(404,'当前主题没有这张个人训练候选')
    value=deepcopy(row)
    if row['status']=='pending':
        original=SimpleNamespace(session_id=None,thread_id=row['thread_id'])
        try:
            current=context_at(db,conn,original,row['context_query'])
            valid=current['context_version']==row['context_version']
        except HTTPException:
            valid=False
        value['status']='pending' if valid else 'expired'
    value['adoption_ready']=value['status']=='pending'
    value['notice']=NOTICE
    return value


def read_proposal(db, body, args):
    """重启或多轮续改都按数据库头指针重读，不从旧模型文本恢复参数。"""
    args=ProposalRead.model_validate(args)
    with db.connect() as conn:
        conn.execute('BEGIN')
        head=db.read(conn,'personal_training_heads',scope_key(body))
        identity=args.id or (head or {}).get('id')
        return proposal_at(db,conn,identity,body) if identity else {'status':'none','notice':NOTICE}


def personal_proposal_for_model(value):
    """保留完整可续改方案、窗口和依据版本；本人原话及重复审计字段留在原始事实和卡片中。"""
    if not isinstance(value.get('plan'),dict):
        return value
    fields=('id','status','adoption_ready','plan','start_date','end_date','context_version',
            'based_on','replaced_by','fallback','reason','notice')
    return {key:deepcopy(value[key]) for key in fields if key in value}


def propose(db, body, args):
    """模型只保存幂等候选；连续修改要引用最新前继，采用前不生成正式计划或Wiki。"""
    args=PersonalTrainingProposal.model_validate(args)
    head_id=scope_key(body)
    if not args.source_quote.strip() or args.source_quote not in body.text:
        raise HTTPException(422,'source_quote必须逐字摘自本轮本人消息')
    identity='personal-training:'+fingerprint([body.request_id,head_id,args.model_dump(mode='json')])[:32]
    with db.transaction() as conn:
        existing=db.read(conn,'personal_training_proposals',identity)
        if existing:
            return proposal_at(db,conn,identity,body)
        context=context_at(db,conn,body,query_for(args))
        if context['context_version']!=args.context_version:
            raise HTTPException(409,'实际记录、个人资料、有效约束或日期已变，请重新读取个人训练上下文')
        head=db.read(conn,'personal_training_heads',head_id)
        prior=proposal_at(db,conn,head['id'],body) if head else None
        pending=prior if prior and prior['status']=='pending' else None
        if args.based_on!=(pending or {}).get('id'):
            raise HTTPException(409,'请重读本主题当前个人训练候选，续改引用其编号')
        fallback=args.fallback or (pending or {}).get('fallback','')
        if not fallback.strip():
            raise HTTPException(422,'新方案需明确停止/调整条件；续改可省略以保留前继原文')
        timestamp=now()
        row={'id':identity,'status':'pending','head_id':head_id,'thread_id':body.thread_id,
            **args.model_dump(mode='json'),'fallback':fallback,'context_query':context['query'],'created_at':timestamp}
        db.write(conn,'personal_training_proposals',identity,row)
        db.write(conn,'personal_training_heads',head_id,{'id':identity})
        if pending:
            old=db.read(conn,'personal_training_proposals',pending['id'])
            db.write(conn,'personal_training_proposals',pending['id'],{**old,'status':'superseded','replaced_by':identity})
        return proposal_at(db,conn,identity,body)


def adopt(db, identity):
    """业务采用入口原子创建方案与草稿，供界面或 Agent 调用；重复采用不重复建单。"""
    with db.transaction() as conn:
        row=proposal_at(db,conn,identity)
        if row['status']=='confirmed':
            return row
        if not row['adoption_ready']:
            raise HTTPException(409,'候选已采用、取消或依据过期，请重新核对')
        spec=PersonalTrainingPlan.model_validate(row['plan'])
        items=[]
        setup=[]
        for index,item in enumerate(spec.items,1):
            item_id=f'personal-{index}'
            evidence={key:{'value':value,'kind':'inferred','reviewed':True,'needs_review':False}
                for key,value in item.model_dump().items() if key in {'sets','reps','duration_seconds','rest_seconds'} and value is not None}
            items.append({'id':item_id,'name':item.name,'variant':item.variant,'equipment':item.equipment,
                'rationale':{'value':item.rationale,'kind':'inferred','reviewed':True} if item.rationale else None,
                'cues':[{'value':'本人采用的建议重量口径：'+WEIGHT_LABELS[item.weight_basis],'kind':'inferred','reviewed':True}] if item.weight_basis else
                    ([{'value':'重量数值按原样保存，口径未填，不表示满足自动进阶条件。','kind':'inferred','reviewed':True}] if item.weight_kg is not None else []),**evidence})
            setup.append({'item_id':item_id,'sets':item.sets,'reps':item.reps,'duration_seconds':item.duration_seconds,
                'rest_seconds':item.rest_seconds,'weight_kg':item.weight_kg,'set_targets':[]})
        draft=normalize_draft(Draft(title=spec.title,items=items,notes=[NOTICE],summary='本人采用的Agent个人补充建议；不是博主原安排或已完成记录'),db)
        plan=persist_plan(conn,db,make_plan(draft,'personal'))
        plan['personal_training_proposal_id']=identity
        db.write(conn,'plans',plan['id'],plan)
        sheet_id='personal-sheet:'+fingerprint(identity)[:32]
        sheet={'id':sheet_id,'plan_id':plan['id'],'title':plan['title'],'plan':deepcopy(plan),'setup':setup,
            'choices':{i['id']:i['id'] for i in plan['items']},'order':[i['id'] for i in plan['items']],
            'status':'draft','revision':1,'created_at':now(),'session_id':None,
            'personal_training_basis':{'proposal_id':identity,'thread_id':row['thread_id'],'query':row['context_query'],'version':row['context_version']}}
        readiness(sheet)
        db.write(conn,'sheets',sheet_id,sheet)
        row.update(status='confirmed',adoption_ready=False,plan_id=plan['id'],sheet_id=sheet_id,confirmed_at=now())
        db.write(conn,'personal_training_proposals',identity,row)
        return row


def validate_sheet(db, conn, sheet):
    """首次执行前仍核对候选所依据的实际和约束；不把采用当作已训练或永久适用。"""
    basis=sheet.get('personal_training_basis')
    if basis:
        body=SimpleNamespace(session_id=None,thread_id=basis['thread_id'])
        if context_at(db,conn,body,basis['query'])['context_version']!=basis['version']:
            raise HTTPException(409,'个人补充方案的依据已变化，请重新核对并准备候选')


def register_personal_training(app, db):
    """读取、采用与拒绝接口；界面和 Agent 共用同一领域校验。"""
    @app.get('/api/personal-training/proposals/{identity}')
    def read(identity: str):
        """读取自己库中的当前候选状态，不调用模型。"""
        with db.connect() as conn:
            conn.execute('BEGIN')
            return proposal_at(db,conn,identity)

    @app.post('/api/personal-training/proposals/{identity}/adopt')
    def confirm(identity: str):
        """采用只落个人计划与草稿，就绪和开始由相应业务入口执行。"""
        return adopt(db,identity)

    @app.post('/api/personal-training/proposals/{identity}/reject')
    def reject(identity: str):
        """本人取消待确认建议，不删除历史或改变已有计划。"""
        with db.transaction() as conn:
            row=proposal_at(db,conn,identity)
            if row['status']=='rejected':
                return row
            if row['status']!='pending':
                raise HTTPException(409,'候选状态已变化，请刷新')
            row.update(status='rejected',adoption_ready=False,rejected_at=now())
            db.write(conn,'personal_training_proposals',identity,row)
            return row
