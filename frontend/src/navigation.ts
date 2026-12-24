import { MessageSquare, Utensils, ChartNoAxesCombined, CalendarDays } from 'lucide-react';

export type Tab = 'chat' | 'board' | 'meals' | 'plans' | 'library' | 'history' | 'bridge' | 'analytics' | 'personal' | 'profile' | 'memory' | 'evaluations' | 'realCases' | 'observability' | 'businessReviews' | 'architecture';
export type PlanFilter = 'all' | 'original' | 'personal' | 'deleted';
export type HistoryFilter = 'all' | 'active' | 'completed' | 'deleted';
export type LibraryMode = 'saved' | 'reference';
export type ProfileSection = 'details' | 'services' | 'access';
export type Destination = { tab: Tab; planId?: string; sessionId?: string; threadId?: string; newChat?: boolean;
  planFilter?: PlanFilter; historyFilter?: HistoryFilter; libraryMode?: LibraryMode; profileSection?: ProfileSection; knowledgeSection?: 'meals'; mealDiary?: boolean };
export const primaryNav = [
  { id: 'chat', title: '对话', icon: MessageSquare },
  { id: 'board', title: '训练看板', icon: CalendarDays },
  { id: 'meals', title: '饮食库', icon: Utensils },
  { id: 'evaluations', title: '评测', icon: ChartNoAxesCombined },
] as const;
export type NavGroup = typeof primaryNav[number]['id'];

export function navigationOwner(tab: Tab): NavGroup {
  // 次级业务入口归属其证据或任务主线，保持侧栏高亮一致。
  if (tab === 'memory' || tab === 'library' || tab === 'evaluations' || tab === 'realCases' || tab === 'observability' || tab === 'businessReviews') return 'evaluations';
  if (tab === 'meals' || tab === 'personal') return 'meals';
  if (tab === 'board' || tab === 'analytics') return 'board';
  return 'chat';
}

export function navigationLabel(destination: Destination): string {
  // 面包屑使用实际打开的子入口，参考库保留独立标题。
  if (destination.tab === 'plans') return '候选与方案';
  if (destination.tab === 'history') return '实际训练记录';
  if (destination.tab === 'profile') return '个人设置';
  if (destination.tab === 'architecture') return '架构与权限';
  if (destination.tab === 'realCases') return '真实案例';
  if (destination.tab === 'observability') return '运行观测';
  if (destination.tab === 'businessReviews') return '业务评审';
  if (destination.tab === 'bridge') return '训记衔接';
  if (destination.tab === 'analytics') return '训练面板';
  if (destination.tab === 'personal') return '饮食与身体';
  if (destination.tab === 'meals' && destination.mealDiary) return '饮食记录';
  if (destination.tab === 'memory') return destination.knowledgeSection === 'meals' ? '饮食库' : '知识库';
  if (destination.tab === 'library') return destination.libraryMode === 'reference' ? '动作参考库' : '动作 Wiki';
  return primaryNav.find(item => item.id === destination.tab)?.title || '';
}
