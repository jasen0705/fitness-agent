import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { AlertCircle, ArrowLeft, Check, LoaderCircle, Play, X } from 'lucide-react';
import { token, apiUrl } from './api';
import type { Evidence } from './types';

export const id = () => crypto.randomUUID();
// 生成随机唯一 ID
export const date = (v?: string | null) => v ? new Date(v.endsWith('Z') || v.includes('+') ? v : `${v}Z`).toLocaleDateString('zh-CN', { month: 'long', day: 'numeric' }) : '—';
// 将时间字符串格式化为中文日期
export const time = (n?: number | null) => n == null ? '—' : `${Math.floor(n / 60).toString().padStart(2, '0')}:${Math.floor(n % 60).toString().padStart(2, '0')}`;
// 将秒数格式化为 mm:ss 时间
export const kindText: Record<string, string> = { explicit: '原视频明确', observed: '画面观察', inferred: 'AI 推断', user: '本人填写' };
export const scopeText: Record<string,string> = {prescription:'原视频安排',creator_actual:'博主实际完成',example:'举例',teaching:'博主讲解',opinion:'博主观点',unknown:'用途待核对'};
export function ErrorBox({ error }: { error?: string | null }) { return error ? <div className="notice error" role="alert"><AlertCircle size={18}/><span>{error}</span></div> : null; }
// 渲染错误提示框
export function Loading() { return <div className="loading" role="status"><LoaderCircle size={22} className="spin"/>加载中</div>; }
// 渲染加载中指示器
export function Empty({ icon, title, text, children }: { icon?: ReactNode; title: string; text: string; children?: ReactNode }) { return <div className="empty"><div className="empty-icon">{icon}</div><h2>{title}</h2><p>{text}</p>{children}</div>; }
// 渲染空状态占位内容
export function Back({ children, onClick }: { children: ReactNode; onClick: () => void }) { return <button type="button" className="back" onClick={onClick}><ArrowLeft size={16}/>{children}</button>; }
// 渲染返回按钮
export function SectionHead({ eyebrow, title, subtitle, children }: { eyebrow?: string; title: string; subtitle?: string; children?: ReactNode }) { return <header className="section-head"><div>{eyebrow && <p className="eyebrow">{eyebrow}</p>}<h1>{title}</h1>{subtitle && <p className="subtitle">{subtitle}</p>}</div>{children && <div className="head-actions">{children}</div>}</header>; }
// 渲染页面标题栏
export function useAction() {
// 封装异步操作的加载、错误与成功反馈
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [message, setMessage] = useState('');
  const locked = useRef(false), mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  async function act(fn: () => Promise<void>, success = '') {
  // 执行异步操作并管理 busy、错误与成功消息
    if (locked.current || !mounted.current) return;
    locked.current = true; setBusy(true); setError(''); setMessage('');
    try { await fn(); if (mounted.current) setMessage(success); }
    catch (err) { if (mounted.current) setError(err instanceof Error ? err.message : '操作失败，请重试。'); }
    finally { locked.current = false; if (mounted.current) setBusy(false); }
  }
  return { busy, error, message, act, feedback: <><ErrorBox error={error}/>{message && <div className="notice success" role="status"><Check size={17}/>{message}</div>}</> };
}
export function useResource<T>(loader: () => Promise<T>, key = '') {
// 加载远程数据并提供错误与刷新能力
  const [data, setData] = useState<T | null>(null), [error, setError] = useState(''), [version, setVersion] = useState(0);
  const load = useRef(loader); load.current = loader;
  useEffect(() => { let current = true; setError(''); load.current().then(v => { if (current) setData(v); }).catch(e => { if (current) setError(String(e.message || e)); }); return () => { current = false; }; }, [key, version]);
  return { data, error, reload: () => setVersion(v => v + 1), setData };
}
interface ModalLayer { dialog: HTMLDivElement; backdrop: HTMLDivElement; returnFocus: HTMLElement | null }
const modalLayers: ModalLayer[] = [];
let bodyOverflowBeforeModals = '';
const topModal = () => modalLayers[modalLayers.length - 1];
// 返回最顶层的弹窗层
function updateModalLayers() {
// 更新各弹窗层的层级与焦点遮蔽状态
  const top = topModal();
  modalLayers.forEach((layer, index) => {
    const covered = layer !== top && !layer.dialog.contains(top?.dialog || null);
    layer.backdrop.inert = covered;
    if (covered) layer.backdrop.setAttribute('aria-hidden', 'true');
    else layer.backdrop.removeAttribute('aria-hidden');
    layer.dialog.setAttribute('aria-modal', String(layer === top));
    layer.backdrop.style.zIndex = String(100 + index);
  });
}
export function Modal({ title, children, onClose, wide = false }: { title: string; children: ReactNode; onClose: () => void; wide?: boolean }) {
// 渲染可聚焦、支持键盘导航的模态弹窗
  const ref = useRef<HTMLDivElement>(null), backdrop = useRef<HTMLDivElement>(null), close = useRef(onClose); close.current = onClose;
  const requestClose = () => { if (topModal()?.dialog === ref.current) close.current(); };
  // 仅当为最顶层弹窗时关闭
  useEffect(() => {
    if (!ref.current || !backdrop.current) return;
    const layer: ModalLayer = { dialog: ref.current, backdrop: backdrop.current, returnFocus: document.activeElement as HTMLElement | null };
    if (!modalLayers.length) bodyOverflowBeforeModals = document.body.style.overflow;
    modalLayers.push(layer);
    document.body.style.overflow = 'hidden';
    // Move focus before hiding a covered dialog from assistive technology.
    layer.dialog.focus();
    updateModalLayers();
    const listener = (e: KeyboardEvent) => {
    // 处理 Escape 与 Tab 键的键盘导航
      if (topModal() !== layer) return;
      if (e.key === 'Escape') {
        e.preventDefault(); e.stopImmediatePropagation(); close.current();
        return;
      }
      if (e.key === 'Tab') {
        const focusable = Array.from(layer.dialog.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],video[controls],summary,[tabindex]:not([tabindex="-1"])'))
          .filter(element => element.tabIndex >= 0 && element.getClientRects().length > 0 && !element.closest('[inert], [hidden]'));
        if (!focusable.length) { e.preventDefault(); layer.dialog.focus(); return; }
        const first = focusable[0], last = focusable[focusable.length - 1];
        const active = document.activeElement;
        if (e.shiftKey && (active === first || active === layer.dialog || !layer.dialog.contains(active))) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && (active === last || active === layer.dialog || !layer.dialog.contains(active))) { e.preventDefault(); first.focus(); }
      }
    };
    const keepFocus = (e: FocusEvent) => {
    // 保持焦点不离开当前弹窗
      if (topModal() === layer && !layer.dialog.contains(e.target as Node)) layer.dialog.focus();
    };
    document.addEventListener('keydown', listener, true);
    document.addEventListener('focusin', keepFocus);
    return () => {
      document.removeEventListener('keydown', listener, true);
      document.removeEventListener('focusin', keepFocus);
      const wasTop = topModal() === layer;
      const index = modalLayers.indexOf(layer);
      if (index >= 0) modalLayers.splice(index, 1);
      // An outer modal may unmount first during navigation; retain a live return target.
      for (const remaining of modalLayers) {
        if (remaining.returnFocus && layer.dialog.contains(remaining.returnFocus)) remaining.returnFocus = layer.returnFocus;
      }
      updateModalLayers();
      if (!modalLayers.length) document.body.style.overflow = bodyOverflowBeforeModals;
      if (wasTop) {
        const top = topModal(), previous = layer.returnFocus;
        if (previous?.isConnected && (!top || top.dialog.contains(previous))) previous.focus();
        else top?.dialog.focus();
      }
    };
  }, []);
  return <div ref={backdrop} className="modal-backdrop" onClick={e => { if (e.target === e.currentTarget) requestClose(); }}><div ref={ref} tabIndex={-1} role="dialog" aria-modal="true" aria-label={title} className={`modal ${wide ? 'wide' : ''}`}><header className="modal-head"><h2>{title}</h2><button type="button" className="icon-button" aria-label="关闭" onClick={requestClose}><X size={20}/></button></header>{children}</div></div>;
}
export interface Clip { source: string; at: number; end?: number | null; title?: string }
export function VideoModal({ clip, onClose }: { clip: Clip; onClose: () => void }) {
// 渲染回看原视频的弹窗
  const [error, setError] = useState(false);
  return <Modal title={clip.title || '回看原视频'} wide onClose={onClose}><video className="video-player" controls playsInline preload="metadata" src={apiUrl(`/media/${encodeURIComponent(clip.source)}?token=${encodeURIComponent(token())}`)} onLoadedMetadata={e => { e.currentTarget.currentTime = clip.at; }} onError={() => setError(true)}/><div className="video-caption"><span>片段起点 {time(clip.at)}{clip.end != null && ` · 终点 ${time(clip.end)}`}</span><span>原始来源</span></div>{error && <ErrorBox error="视频暂时无法播放。请确认源文件已导入、服务在线且访问码有效。"/>}</Modal>;
}
export function EvidenceView({ evidence, source, onPlay, suffix = '' }: { evidence?: Evidence | null; source?: string | null; onPlay: (clip: Clip) => void; suffix?: string }) {
// 渲染证据值、类型标签与回看链接
  if (!evidence) return <span className="muted">未说明</span>;
  const sourceId = evidence.source_id || source;
  return <span className="evidence"><span className="evidence-value">{evidence.value}{suffix}</span><span className={`tag ${(evidence.kind === 'inferred' && !evidence.reviewed && evidence.semantic_review?.status !== 'passed') || evidence.needs_review ? 'amber' : 'quiet'}`}>{evidence.reviewed?'已人工核对':evidence.needs_review ? '待确认' : evidence.semantic_review?.status==='passed' ? 'JEV 核对通过' : kindText[evidence.kind]}</span>{evidence.scope && evidence.kind!=='user' && <span className="tag quiet">{scopeText[evidence.scope]}</span>}{sourceId && evidence.start_seconds != null && <button type="button" className="time-link" onClick={() => onPlay({ source: sourceId, at: evidence.start_seconds!, end: evidence.end_seconds, title: '回看内容依据' })}><Play size={12}/>{time(evidence.start_seconds)}</button>}</span>;
}

export function RepetitionEvidence({ reps, intensity, source, onPlay }: { reps?: Evidence | null; intensity?: Evidence | null; source?: string | null; onPlay: (clip: Clip) => void }) {
  // 在同一个次数 / RM 区域展示原有证据，同时保留各自的出处和核对状态。
  const entries = [reps, intensity].filter((entry): entry is Evidence => Boolean(entry));
  return <span className="repetition-evidence">{entries.length ? entries.map((entry, index) => <EvidenceView key={index} evidence={entry} source={source} onPlay={onPlay}/>) : <span className="muted">未说明</span>}</span>;
}
