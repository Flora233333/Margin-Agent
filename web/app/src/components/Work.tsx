/*
 * 过程区：一次执行（attempt）的思考与工具调用，可折叠。执行中默认展开；看着它结束的（回答也写完了），
 * 标题换成“思考与检索 · n 步”后停留 0.7 秒再收起，接着下面的回答按“结论 → 正文”出场
 * （Answer.tsx，同设计稿 demo.js 的 finishWork）；打开时已经结束的直接收着。用户手动点过之后就按用户的来。
 *
 * 每一步先显示思考（step.reasoning），再显示工具调用；最后一轮还没有 step 事件时，
 * 显示实时片段拼起来的思考（live），step 一到就被完整思考替换（规则见 timeline.ts）。
 * M2.5 起前后各多一项：第一项“理解题目”（标题、判断的答案格式），最后一项“撰写回答”。
 * 深度调研（research）换成：列清单 → 等确认 → 每项一组步骤 → 写初稿 → 审核和修改。
 */

import { type ReactNode, useEffect, useState } from 'react'
import { type AnswerFormat, FORMAT_LABEL } from '../api'
import { FOLD_DELAY_MS } from '../motion'
import {
  type Attempt, type Checklist, type Confirmed, hasDraft, hasEndedHarness, isDrafting, researchLabel, reviewStage,
  reviewSteps, turnOf, workLabel,
} from '../timeline'
import { Icon } from './Icons'
import { ItemGroup, StageItem, ThoughtItem, ToolItem, UnderstandItem } from './StepItem'

/**
 * 过程区标题：文字变了时，旧文字上移淡出、新文字从下方淡入（base.css 的 .is-leaving / .is-entering，两段叠在同一格里）。
 * 淡入播完要去掉 is-entering：执行中标题的“扫光”动画只加在没有这两个类的文字上。
 */
function SwapLabel({ text }: { text: string }) {
  const [label, setLabel] = useState({ text, leaving: '', n: 0, entering: false })
  if (text !== label.text) {
    setLabel({ text, leaving: label.text, n: label.n + 1, entering: true })
  }
  return (
    <span className="work-label">
      {label.leaving && (
        <span key={`out${label.n}`} className="is-leaving" onAnimationEnd={() => setLabel((l) => ({ ...l, leaving: '' }))}>
          {label.leaving}
        </span>
      )}
      <span
        key={`in${label.n}`}
        className={label.entering ? 'is-entering' : undefined}
        onAnimationEnd={(e) => e.animationName === 'label-in' && setLabel((l) => ({ ...l, entering: false }))}
      >
        {label.text}
      </span>
    </span>
  )
}

export interface Research {
  checklist: Checklist | null
  confirmed: Confirmed | null
}

/** 深度调研的过程：每一项的步骤收在一组里 */
function researchItems(attempt: Attempt, checklist: Checklist | null, confirmed: Confirmed | null): ReactNode[] {
  const active = attempt.status === 'queued' || attempt.status === 'running'
  const items: ReactNode[] = []
  if (!checklist) {
    return active ? [<StageItem key="plan" icon="note" title="正在列清单…" detail="找出要查的文档，定下查哪几项" current />] : []
  }
  if (attempt.status === 'waiting') {
    // 宽屏时清单就在右边；窄屏时右栏排在正文下面，要滚过去才看得到
    const goto = () => document.querySelector('.research')?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    items.push(
      <StageItem key="plan" icon="note" current detail="可以增减，也可以换文档"
        title={<>列出了 {checklist.proposed.length} 项 <button className="link-btn" type="button" onClick={goto}>去确认</button></>} />,
    )
  } else {
    items.push(
      <StageItem key="plan" icon="note" title={confirmed ? '清单已确认' : '列出清单'} current={false}
        detail={confirmed ? `查 ${confirmed.items.length} 项，只在选中的 ${confirmed.document_ids.length} 份文档里查` : undefined} />,
    )
  }
  if (!confirmed) {
    return items
  }
  for (const [i, item] of confirmed.items.entries()) {
    const steps = attempt.steps.filter((step) => step.item_no === i + 1)
    if (steps.length > 0 || attempt.items[i + 1]) {
      items.push(
        <ItemGroup key={`i${i + 1}`} no={i + 1} name={item.name} steps={steps} progress={attempt.items[i + 1]} active={active} />,
      )
    }
  }
  const drafted = hasDraft(attempt) || attempt.written !== null
  if (isDrafting(attempt, confirmed.items.length) || drafted) {
    const detail = attempt.written?.error ? '没有写成，查到的证据在右边'
      : attempt.answer && !drafted ? `已写 ${attempt.answer.length} 字` : '只用核对过的证据'
    items.push(
      <StageItem key="draft" icon="note" title={drafted ? '写初稿' : '正在写初稿…'} detail={detail} current={!drafted} />,
    )
  }
  for (const step of reviewSteps(attempt)) {
    items.push(<ToolItem key={`r${step.step_no}`} step={step} current={false} />)
  }
  const stage = reviewStage(attempt)
  if (stage) {
    items.push(<StageItem key={`stage${attempt.steps.length}`} icon="note" title={stage} current />)
  }
  return items
}

interface Props {
  attempt: Attempt
  research: Research | null // 深度调研才有
  watched: boolean // 看着这次执行结束（不是打开页面时就已经结束），见 RunPage
  citeNos: Map<number, number>
  // 这次执行正在理解题目（第一次执行、标题还没有）：第一项先占位转圈，结果到了原地换成标题
  understanding: boolean
  atUserLimit?: boolean // 本人前面已有 >= 3 道未结束提问占满个人同时上限
}

export function Work({ attempt, research, watched, citeNos, understanding, atUserLimit = false }: Props) {
  const [userOpen, setUserOpen] = useState<boolean | null>(null)
  const running = attempt.status === 'running'
  const active = running || attempt.status === 'queued' || attempt.status === 'waiting'
  // 结束的那一次渲染就把 holding 设上（渲染中更新 state，同 SwapLabel），不会先收起一帧再展开
  const [wasActive, setWasActive] = useState(active)
  const [holding, setHolding] = useState(false)
  if (wasActive !== active) {
    setWasActive(active)
    setHolding(!active && watched)
  }
  useEffect(() => {
    if (!holding) {
      return
    }
    const timer = setTimeout(() => setHolding(false), FOLD_DELAY_MS)
    return () => clearTimeout(timer)
  }, [holding])
  const open = userOpen ?? (active || holding)
  // 实时片段里思考（reasoning）和正文（content，模型在调用工具前说的话）都显示
  const live = attempt.live ? [attempt.live.reasoning, attempt.live.content].filter(Boolean).join('\n\n') : ''
  const understood = attempt.understood
  // 旧题（M2.5 之前）结束时没有撰写的回答，不显示这一项
  const composing = attempt.answer !== '' || attempt.written !== null || (running && hasEndedHarness(attempt))
  const written = attempt.written

  // 确认之前就停掉的那几次执行，后来确认的清单和它没有关系
  const confirmed = research?.confirmed && attempt.id >= research.confirmed.attempt_id ? research.confirmed : null
  const items: ReactNode[] = research ? researchItems(attempt, research.checklist, confirmed) : []
  // 理解题目和 Harness 并行：执行一开始就占住第一项（转圈），下面的思考照常出现；
  // 结果到了同一个条目（key 不变）原地换成标题，不会在顶上突然插进一条、把下面整体往下推
  if (understood) {
    const detail = [`答案格式：${FORMAT_LABEL[understood.answer_format as AnswerFormat]}`, understood.label]
    items.push(
      <UnderstandItem key="understood" title={<>理解题目 <q>{understood.title}</q></>}
        detail={detail.filter(Boolean).join(' · ')} />,
    )
  } else if (understanding) {
    items.push(<UnderstandItem key="understood" title={null} detail={null} />)
  }
  const steps = research ? [] : attempt.steps
  steps.forEach((step, i) => {
    const last = running && !live && !composing && i === attempt.steps.length - 1
    if (step.reasoning) {
      items.push(<ThoughtItem key={`t${turnOf(step)}`} text={step.reasoning} />)
    }
    items.push(<ToolItem key={`s${step.step_no}`} step={step} current={last} citeNo={citeNos.get(step.step_no)} />)
  })
  if (live) {
    // key 和这一轮 step 到达后的完整思考相同（t + 轮次）：到达时原地换成完整思考
    items.push(<ThoughtItem key={`t${attempt.live!.turn}`} text={live} current />)
  }
  if (composing && !research) {
    // 撰写中正文不在下面逐字显示（写完才按顺序出场），这里显示写了多少字，表示它在动
    const detail = written
      ? written.error ? '没有写成，下面显示提交的答案和依据' : `引用 ${written.citations?.length ?? 0} 处`
      : attempt.answer ? `已写 ${attempt.answer.length} 字` : attempt.waiting && '排队等模型…'
    items.push(
      <StageItem key="compose" icon="note" title={written ? '撰写回答' : '正在撰写回答…'}
        detail={detail || undefined} current={!written} />,
    )
  }

  const classes = ['work', open && 'is-open', active && attempt.status !== 'waiting' && 'is-running'].filter(Boolean).join(' ')
  return (
    <section className={classes}>
      <button className="work-head" type="button" aria-expanded={open} onClick={() => setUserOpen(!open)}>
        <Icon name="chev" className="icon chev" />
        <SwapLabel text={research ? researchLabel(attempt, confirmed?.items.length ?? 0, atUserLimit) : workLabel(attempt, atUserLimit)} />
        <span className="pulse" aria-hidden="true">
          <i />
          <i />
          <i />
        </span>
      </button>
      <div className="work-body-wrap reveal">
        <div className="reveal-inner">
          <div className="work-body">
            {/*
              所有条目放在同一个数组里渲染（items），不要拆成“步骤数组 + 单独的实时思考”几块：
              React 只在同一个数组的兄弟之间按 key 认出“同一个元素”。实时思考（key t3）原来单独占一个位置，
              step 3 到达后完整思考（也是 t3）出现在步骤数组里，位置不同，React 就删掉旧的、新建一个，
              新建的条目重播 0.5 秒的出现动画——长长一段思考从上往下重新展开一遍，整个过程区跳一下。
              放进同一个数组后，t3 原地保留，只换文字。
            */}
            <ol className="steps">{items}</ol>
          </div>
        </div>
      </div>
    </section>
  )
}
