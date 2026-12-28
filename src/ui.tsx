import type { ReactNode } from 'react';

/* ------------------------------------------------------------------ */
/* Brand mark                                                          */
/* ------------------------------------------------------------------ */

export function Logo({ size = 24, active = false }: { size?: number; active?: boolean }) {
  return (
    <span
      className="rd-logo"
      data-active={active ? 'true' : 'false'}
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <svg viewBox="0 0 24 24" width={size * 0.66} height={size * 0.66} fill="none">
        <path
          d="M12 2.6 20.6 7.4v9.2L12 21.4 3.4 16.6V7.4L12 2.6Z"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinejoin="round"
          opacity="0.55"
        />
        <path
          d="M12 6.4 17 9.2v5.6L12 17.6 7 14.8V9.2L12 6.4Z"
          fill="url(#rd-logo-grad)"
        />
        <defs>
          <linearGradient id="rd-logo-grad" x1="7" y1="6" x2="17" y2="18" gradientUnits="userSpaceOnUse">
            <stop stopColor="#9cc4ff" />
            <stop offset="1" stopColor="#4f7fe0" />
          </linearGradient>
        </defs>
      </svg>
    </span>
  );
}

/* ------------------------------------------------------------------ */
/* Rows / fields                                                       */
/* ------------------------------------------------------------------ */

export function Row({
  icon,
  title,
  sub,
  danger,
  onClick,
  ariaLabel,
}: {
  icon?: ReactNode;
  title: string;
  sub?: string;
  danger?: boolean;
  onClick: () => void;
  ariaLabel?: string;
}) {
  return (
    <button
      type="button"
      className={`rd-row${danger ? ' rd-row-danger' : ''}`}
      onClick={onClick}
      aria-label={ariaLabel ?? title}
    >
      {icon ? <span className="rd-row-icon">{icon}</span> : null}
      <span className="rd-row-main">
        <span className="rd-row-title">{title}</span>
        {sub ? <span className="rd-row-sub">{sub}</span> : null}
      </span>
      <span className="rd-row-chev" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
          <path d="M9.5 5.5 16 12l-6.5 6.5" />
        </svg>
      </span>
    </button>
  );
}

export function Field({
  label,
  hint,
  children,
  htmlFor,
}: {
  label: string;
  hint?: string;
  children: ReactNode;
  htmlFor?: string;
}) {
  return (
    <div className="rd-field">
      <label className="rd-field-label" htmlFor={htmlFor}>
        {label}
      </label>
      {children}
      {hint ? <p className="rd-field-hint">{hint}</p> : null}
    </div>
  );
}

export function Switch({
  checked,
  onChange,
  label,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      className="rd-switch"
      onClick={() => onChange(!checked)}
    >
      <span className="rd-switch-knob" />
    </button>
  );
}

export function Segmented<T extends string>({
  value,
  options,
  onChange,
  label,
}: {
  value: T;
  options: Array<{ value: T; label: string }>;
  onChange: (next: T) => void;
  label: string;
}) {
  return (
    <div className="rd-seg" role="radiogroup" aria-label={label}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          role="radio"
          aria-checked={option.value === value}
          className={`rd-seg-item${option.value === value ? ' is-active' : ''}`}
          onClick={() => onChange(option.value)}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

export function Banner({
  tone = 'info',
  children,
}: {
  tone?: 'info' | 'ok' | 'err';
  children: ReactNode;
}) {
  return (
    <div className={`rd-banner rd-banner-${tone}`} role={tone === 'err' ? 'alert' : 'status'}>
      {children}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="rd-empty">{children}</div>;
}

/* ------------------------------------------------------------------ */
/* Formatting                                                          */
/* ------------------------------------------------------------------ */

const pad = (n: number): string => (n < 10 ? `0${n}` : `${n}`);

export function formatClock(ts: number): string {
  const d = new Date(ts);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatWhen(ts: number, now = Date.now()): string {
  const d = new Date(ts);
  const startOfToday = new Date(now);
  startOfToday.setHours(0, 0, 0, 0);
  const dayStart = new Date(d);
  dayStart.setHours(0, 0, 0, 0);
  const days = Math.round((startOfToday.getTime() - dayStart.getTime()) / 86400000);
  if (days <= 0) return `今天 ${formatClock(ts)}`;
  if (days === 1) return `昨天 ${formatClock(ts)}`;
  if (days < 7) return `${days} 天前`;
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
}

export function memoryKindLabel(kind?: string): string {
  switch ((kind ?? '').toLowerCase()) {
    case 'preference':
      return '偏好';
    case 'habit':
      return '习惯';
    case 'fact':
      return '事实';
    case 'task':
      return '任务';
    case 'note':
      return '笔记';
    default:
      return '记忆';
  }
}

export function historyStatusLabel(status: string): string {
  if (status === 'done') return '完成';
  if (status === 'stopped') return '已停止';
  if (status === 'failed') return '失败';
  return status || '完成';
}

export function keycaps(accelerator: string): string[] {
  return accelerator
    .split('+')
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part) => (part.toLowerCase() === 'space' ? 'Space' : part));
}

/* ------------------------------------------------------------------ */
/* Spinner                                                             */
/* ------------------------------------------------------------------ */

export function Spinner({ size = 14 }: { size?: number }) {
  return (
    <span
      className="rd-spinner"
      style={{ width: size, height: size }}
      aria-hidden="true"
    />
  );
}
