import type { CSSProperties } from 'react';

interface IconProps {
  size?: number;
  className?: string;
  style?: CSSProperties;
}

function svgBase(size: number, className?: string, style?: CSSProperties) {
  return {
    width: size,
    height: size,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.7,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    className,
    style,
    'aria-hidden': true,
    focusable: false,
  };
}

export function IconSparkles({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M12 3.2 13.9 8.6 19.3 10.5 13.9 12.4 12 17.8 10.1 12.4 4.7 10.5 10.1 8.6 12 3.2Z" />
      <path d="M18.6 15.2 19.4 17.4 21.6 18.2 19.4 19 18.6 21.2 17.8 19 15.6 18.2 17.8 17.4 18.6 15.2Z" />
    </svg>
  );
}

export function IconWave({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M3 12h2.2M7.2 8.4v7.2M11 5.2v13.6M14.8 8.4v7.2M18.6 10.2v3.6M21 12h-0.2" />
    </svg>
  );
}

export function IconEye({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M2.5 12S6 5.8 12 5.8 21.5 12 21.5 12 18 18.2 12 18.2 2.5 12 2.5 12Z" />
      <circle cx="12" cy="12" r="2.8" />
    </svg>
  );
}

export function IconEyeOff({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M3.5 3.5l17 17" />
      <path d="M10.6 6.1A9.6 9.6 0 0 1 12 6c5 0 8.6 4 9.5 6a12.9 12.9 0 0 1-3.3 4.1M6.4 7.6A13.6 13.6 0 0 0 2.5 12c.9 2 4.5 6 9.5 6a9.7 9.7 0 0 0 4.5-1.1" />
      <path d="M9.9 9.9a3 3 0 0 0 4.2 4.2" />
    </svg>
  );
}

export function IconBulb({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M9.2 18h5.6M10.2 21h3.6M12 3.2a6 6 0 0 0-3.8 10.6c.6.5.9 1.2.9 2h5.8c0-.8.3-1.5.9-2A6 6 0 0 0 12 3.2Z" />
    </svg>
  );
}

export function IconPalette({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M12 3.2a8.8 8.8 0 1 0 0 17.6c1.2 0 2-.9 2-1.9 0-.5-.2-1-.5-1.3-.3-.4-.5-.8-.5-1.3 0-1.1.9-1.9 2-1.9h1.6a3.2 3.2 0 0 0 3.2-3.2c0-4.4-3.5-8-7.8-8Z" />
      <circle cx="7.9" cy="12.4" r="1" fill="currentColor" stroke="none" />
      <circle cx="9.8" cy="8.4" r="1" fill="currentColor" stroke="none" />
      <circle cx="14.2" cy="7.8" r="1" fill="currentColor" stroke="none" />
    </svg>
  );
}

export function IconKeyboard({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <rect x="2.6" y="6" width="18.8" height="12" rx="2.4" />
      <path d="M6.4 9.6h.1M9.4 9.6h.1M12.4 9.6h.1M15.4 9.6h.1M18.2 9.6h.1M6.4 12.5h.1M9.4 12.5h.1M12.4 12.5h.1M15.4 12.5h.1M18.2 12.5h.1M8.2 15.2h7.6" />
    </svg>
  );
}

export function IconImport({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M12 3.4v11.2M7.4 10.2 12 14.8l4.6-4.6M4.8 20h14.4" />
    </svg>
  );
}

export function IconBookmark({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M6.2 3.4h11.6v17.2L12 16.6l-5.8 4V3.4Z" />
    </svg>
  );
}

export function IconHistory({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M3.4 12a8.6 8.6 0 1 0 2.7-6.4M3.2 4.2v5h5M12 7.6V12l3.1 2" />
    </svg>
  );
}

export function IconMore({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <circle cx="12" cy="12" r="8.8" />
      <circle cx="8.2" cy="12" r="1" fill="currentColor" stroke="none" />
      <circle cx="12" cy="12" r="1" fill="currentColor" stroke="none" />
      <circle cx="15.8" cy="12" r="1" fill="currentColor" stroke="none" />
    </svg>
  );
}

export function IconMic({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <rect x="9" y="2.8" width="6" height="10.4" rx="3" />
      <path d="M5.2 11.2a6.8 6.8 0 0 0 13.6 0M12 18v3.2M8.6 21.2h6.8" />
    </svg>
  );
}

export function IconMicOff({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M9 5.6a3 3 0 0 1 6 1.2v3.6M9 9.4v.8a3 3 0 0 0 5 2.2M5.2 11.2a6.8 6.8 0 0 0 9.9 5.9M18.8 11.2a6.8 6.8 0 0 1-.6 2.8M12 18v3.2M8.6 21.2h6.8M4 3.6l16 16.8" />
    </svg>
  );
}

export function IconStop({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)} strokeWidth={0}>
      <rect x="6" y="6" width="12" height="12" rx="2.6" fill="currentColor" />
    </svg>
  );
}

export function IconGear({ size = 18, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <circle cx="12" cy="12" r="3.1" />
      <path d="M19.3 14.9a1.7 1.7 0 0 0 .3 1.9l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5v.2a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.9.3h.1a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.9v.1a1.7 1.7 0 0 0 1.5 1h.2a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1Z" />
    </svg>
  );
}

export function IconPower({ size = 16, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M12 3.4v8.2" />
      <path d="M7.1 5.9a7.4 7.4 0 1 0 9.8 0" />
    </svg>
  );
}

export function IconClose({ size = 16, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M6 6l12 12M18 6 6 18" />
    </svg>
  );
}

export function IconBack({ size = 16, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M14.5 5.5 8 12l6.5 6.5" />
    </svg>
  );
}

export function IconChevron({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M9.5 5.5 16 12l-6.5 6.5" />
    </svg>
  );
}

export function IconExternal({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5" />
    </svg>
  );
}

export function IconFolder({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M3 7.2A2.2 2.2 0 0 1 5.2 5h3.6l2 2.1h8A2.2 2.2 0 0 1 21 9.3v7.5A2.2 2.2 0 0 1 18.8 19H5.2A2.2 2.2 0 0 1 3 16.8V7.2Z" />
    </svg>
  );
}

export function IconTrash({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M4 7h16M9.2 7V5.2a1 1 0 0 1 1-1h3.6a1 1 0 0 1 1 1V7M6.4 7l.9 11.6A2 2 0 0 0 9.3 20.5h5.4a2 2 0 0 0 2-1.9L17.6 7M10.2 11v5.6M13.8 11v5.6" />
    </svg>
  );
}

export function IconCheck({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)} strokeWidth={2}>
      <path d="M5 12.6 9.6 17 19 7.4" />
    </svg>
  );
}

export function IconWarn({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M12 4.2 21 19.8H3L12 4.2Z" />
      <path d="M12 10v4.2M12 17.1v.2" />
    </svg>
  );
}

export function IconRefresh({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M20 12a8 8 0 1 1-2.3-5.7M20 4.2v4.9h-4.9" />
    </svg>
  );
}

export function IconShield({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M12 3.2 19 6v5.2c0 4.3-2.9 7.8-7 9.6-4.1-1.8-7-5.3-7-9.6V6l7-2.8Z" />
      <path d="M9 12.1l2.1 2.1 4-4.2" />
    </svg>
  );
}

export function IconSend({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <path d="M5 12h13M12.5 6l6 6-6 6" />
    </svg>
  );
}

export function IconInfo({ size = 14, className, style }: IconProps) {
  return (
    <svg {...svgBase(size, className, style)}>
      <circle cx="12" cy="12" r="8.8" />
      <path d="M12 11v5M12 7.8v.2" />
    </svg>
  );
}
