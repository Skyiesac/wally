'use client'

import { useId, useState } from 'react'
import type { ClarificationQuestion, RequirementAnswer } from '@/lib/api/types'

type Selection = { kind: 'option'; label: string } | { kind: 'custom'; value: string } | null

export function ClarificationPanel({ questions, onFinish, onCancel, finishLabel }: {
  questions: ClarificationQuestion[]
  onFinish: (answers: RequirementAnswer[]) => void
  onCancel: () => void
  finishLabel: string
}) {
  const id = useId()
  const [step, setStep] = useState(0)
  const [answers, setAnswers] = useState<Record<number, Selection>>({})
  const current = answers[step] ?? null
  const question = questions[step]
  const last = step === questions.length - 1

  function advance(skip: boolean) {
    const saved = skip ? { ...answers, [step]: null } : answers
    if (!last) {
      setAnswers(saved)
      setStep(step + 1)
      return
    }
    const confirmed = questions.flatMap((item, index) => {
      const selected = saved[index]
      const answer = selected?.kind === 'option' ? selected.label : selected?.value.trim()
      const detail = selected?.kind === 'option'
        ? item.options.find((option) => option.label === selected.label)?.description : undefined
      return answer ? [{ question: item.question, answer, detail }] : []
    })
    onFinish(confirmed)
  }

  const choice = 'flex cursor-pointer items-start gap-2 rounded-lg border border-[#e8d0bd] px-2.5 py-2 has-[:checked]:border-[#a96c47] has-[:checked]:bg-[#f6e5d5]'

  return (
    <section aria-label="Clarify requirements" className="rounded-xl border border-[#e6cbb6] bg-[#fffaf4] p-3 sm:p-4">
      <div className="flex items-center justify-between gap-3 text-xs">
        <p className="font-semibold text-clay-900">A few details</p>
        <span className="tabular-nums text-clay-800">{step + 1} of {questions.length}</span>
      </div>
      <progress aria-label="Clarification progress" value={step + 1} max={questions.length}
        className="mb-2 mt-1.5 h-1 w-full accent-[#945933]" />
      <fieldset className="min-w-0">
        <legend className="mb-2 text-sm font-semibold leading-5 text-clay-900">{question.question}</legend>
        <div className="space-y-1.5">
          {question.options.map((option) => (
            <label key={option.label} className={choice}>
              <input type="radio" name={id} className="mt-0.5 shrink-0 accent-[#945933]"
                checked={current?.kind === 'option' && current.label === option.label}
                onChange={() => setAnswers({ ...answers, [step]: { kind: 'option', label: option.label } })} />
              <span className="min-w-0">
                <span className="block text-xs font-semibold text-clay-900">{option.label}</span>
                <span className="block text-xs text-clay-800">{option.description}</span>
              </span>
            </label>
          ))}
          <label className={choice}>
            <input type="radio" name={id} className="mt-0.5 shrink-0 accent-[#945933]"
              checked={current?.kind === 'custom'}
              onChange={() => setAnswers({ ...answers, [step]: { kind: 'custom', value: '' } })} />
            <span className="text-xs font-semibold text-clay-900">Custom answer</span>
          </label>
          {current?.kind === 'custom' && (
            <input autoFocus aria-label="Custom answer" value={current.value} maxLength={500}
              onChange={(event) => setAnswers({ ...answers, [step]: { kind: 'custom', value: event.target.value } })}
              className="block w-full rounded-lg border border-[#dec0a9] bg-white px-3 py-2 text-sm text-clay-900" />
          )}
        </div>
      </fieldset>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs">
        <button type="button" className="font-medium text-clay-800 underline"
          onClick={step ? () => setStep(step - 1) : onCancel}>
          Back
        </button>
        <div className="flex flex-wrap items-center gap-2.5">
          <button type="button" onClick={() => onFinish([])} className="text-clay-800 underline">Skip all</button>
          <button type="button" onClick={() => advance(true)} className="text-clay-800 underline">Skip</button>
          <button type="button" onClick={() => advance(false)}
            disabled={!current || (current.kind === 'custom' && !current.value.trim())}
            className="rounded-lg bg-[#804925] px-3 py-1.5 font-semibold text-white disabled:opacity-50">
            {last ? finishLabel : 'Continue'}
          </button>
        </div>
      </div>
    </section>
  )
}
