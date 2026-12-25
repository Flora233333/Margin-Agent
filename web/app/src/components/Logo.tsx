import { MARK_PATH, MARK_VIEW, MARK_WIDTH } from '../mark'

const RED = '#ee5133'

/** 朱线标志。旁边总有“Margin”几个字，所以对读屏软件隐藏 */
export function Logo({ className }: { className: string }) {
  return (
    <svg className={className} viewBox={MARK_VIEW} aria-hidden="true">
      <path d={MARK_PATH} fill="none" stroke={RED} strokeWidth={MARK_WIDTH} strokeLinecap="round" strokeLinejoin="round" />
      <circle cx="416" cy="372" r="32" fill={RED} />
    </svg>
  )
}
