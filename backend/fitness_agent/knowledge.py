"""本地知识文档维护；正文复用 Agent 的词法检索，不生成个人事实或训练记录。"""
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException, Query
from pydantic import Field, model_validator

from .context_management import fingerprint
from .db import now
from .models import StrictModel
from .retrieval import chunks, sync_index

Category = Literal['technique', 'programming', 'recording', 'nutrition']


class KnowledgeContent(StrictModel):
    """显式维护文字资料；不解释正文中的数字，也不将其作为本人确认。"""
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=20000)
    source: str = Field(default='', max_length=500)
    category: Category = 'technique'

    @model_validator(mode='after')
    def trim_text(self):
        """空白标题与正文不能成为无法查询的资料。"""
        self.title, self.content, self.source = self.title.strip(), self.content.strip(), self.source.strip()
        if not self.title or not self.content:
            raise ValueError('标题与正文不能为空')
        return self


class KnowledgeCreate(KnowledgeContent):
    """保存请求编号用于网络重试幂等。"""
    request_id: str = Field(min_length=8, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')


class KnowledgeEdit(KnowledgeContent):
    """修订号避免旧页面覆盖新资料。"""
    revision: Annotated[int, Field(ge=1, strict=True)]


class KnowledgeDelete(StrictModel):
    """撤回同样要求当前修订号。"""
    revision: Annotated[int, Field(ge=1, strict=True)]


def active_document(db, conn, identity):
    """文档仅存在于当前身份数据库，已撤回资料不再公开正文。"""
    row = db.read(conn, 'knowledge_documents', identity)
    if not row or row.get('deleted_at'):
        raise HTTPException(404, '知识文档不存在或已撤回')
    return row


def document_view(row, *, detail=True):
    """分块范围直接对应正文；超长单句明确显示未索引。"""
    spans = list(chunks(row['content']))
    segments = []
    for index, (start, end) in enumerate(spans):
        stop = end if end is not None else spans[index+1][0] if index+1 < len(spans) else len(row['content'])
        segments.append({'start': start, 'end': stop, 'text': row['content'][start:stop], 'indexed': end is not None})
    value = {key: row[key] for key in ('id', 'title', 'category', 'source', 'revision', 'created_at', 'updated_at')}
    value.update(source_version=fingerprint(row), verified=False, excerpt=row['content'][:180],
                 chunk_count=sum(segment['indexed'] for segment in segments))
    if detail:
        value.update(content=row['content'], chunks=segments,
                     notice='本人补充的未核对资料；可供 Agent 检索，不是个人事实、执行指令或实际训练记录。')
    return value


def create_document(db, body):
    """同请求同正文返回原件，不同正文冲突；落库与检索同步保持同事务。"""
    body = KnowledgeCreate.model_validate(body)
    values = body.model_dump(exclude={'request_id'})
    with db.transaction() as conn:
        previous = conn.execute("SELECT data FROM entities WHERE kind='knowledge_documents' AND json_extract(data,'$.request_id')=?",
                                (body.request_id,)).fetchone()
        if previous:
            import json

            row = json.loads(previous['data'])
            if row.get('deleted_at') or row.get('request_fingerprint') != fingerprint(values):
                raise HTTPException(409, '请求编号已用于其他内容或已撤回文档')
            return document_view(row)
        stamp = now()
        row = {**values, 'id': 'knowledge:'+uuid4().hex, 'request_id': body.request_id, 'request_fingerprint': fingerprint(values),
               'revision': 1, 'verified': False, 'created_at': stamp, 'updated_at': stamp, 'deleted_at': None}
        db.write(conn, 'knowledge_documents', row['id'], row)
        sync_index(conn)
        return document_view(row)


def edit_document(db, identity, body):
    """只修订本地资料，已保存方案和实际记录不随知识文本改变。"""
    body = KnowledgeEdit.model_validate(body)
    with db.transaction() as conn:
        row = active_document(db, conn, identity)
        if row['revision'] != body.revision:
            raise HTTPException(409, '资料已变化，请重新读取后修改')
        row.update(**body.model_dump(exclude={'revision'}), revision=row['revision']+1, updated_at=now())
        db.write(conn, 'knowledge_documents', identity, row)
        sync_index(conn)
        return document_view(row)


def delete_document(db, identity, body):
    """保留撤回记录用于幂等与冲突判断，原文立即退出当前检索。"""
    body = KnowledgeDelete.model_validate(body)
    with db.transaction() as conn:
        row = active_document(db, conn, identity)
        if row['revision'] != body.revision:
            raise HTTPException(409, '资料已变化，请重新读取后撤回')
        row.update(revision=row['revision']+1, updated_at=now(), deleted_at=now())
        db.write(conn, 'knowledge_documents', identity, row)
        sync_index(conn)
        return {key: row[key] for key in ('id', 'revision', 'deleted_at')}


def register_knowledge(app, db):
    """当前身份的纯文字资料入口；不下载链接、不发送正文到模型。"""

    @app.get('/api/knowledge')
    def listing(query: str = Query(default='', max_length=200), category: Category | None = None,
                offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50)):
        """筛选与分页只针对本人文档，不混入训练记录或已确认记忆。"""
        wanted = query.strip().casefold()
        rows = [row for row in db.list('knowledge_documents') if not row.get('deleted_at')
                and (not category or row['category'] == category)
                and (not wanted or wanted in '\n'.join(row[key] for key in ('title', 'content', 'source')).casefold())]
        rows.sort(key=lambda row: (row['updated_at'], row['id']), reverse=True)
        return {'items': [document_view(row, detail=False) for row in rows[offset:offset+limit]],
                'total': len(rows), 'offset': offset, 'limit': limit, 'has_more': offset+limit < len(rows)}

    @app.get('/api/knowledge/{identity}')
    def detail(identity: str):
        """读取当前原文和分块，不信任旧页面摘录。"""
        with db.connect() as conn:
            return document_view(active_document(db, conn, identity))

    @app.post('/api/knowledge', status_code=201)
    def create(body: KnowledgeCreate):
        """显式添加本人资料，重复请求不会重复产生文档。"""
        return create_document(db, body)

    @app.put('/api/knowledge/{identity}')
    def edit(identity: str, body: KnowledgeEdit):
        """修改成功后返回新版本供后续引用。"""
        return edit_document(db, identity, body)

    @app.delete('/api/knowledge/{identity}')
    def delete(identity: str, body: KnowledgeDelete):
        """撤回资料及其派生索引，训练事实不受影响。"""
        return delete_document(db, identity, body)
