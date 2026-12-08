'use client'

import { useQuery } from '@tanstack/react-query'
import { useId } from 'react'
import { apiClient } from '@/lib/api/client'
import type { StyleSelection } from '@/lib/api/types'

export function StyleGallery({ value, onChange, disabled = false }: {
  value: StyleSelection
  onChange: (style: StyleSelection) => void
  disabled?: boolean
}) {
  const id = useId()
  const styles = useQuery({ queryKey: ['style-presets'], queryFn: () => apiClient.getStyles(), staleTime: Infinity })
  const choices = [{ id: 'auto', name: 'Auto', description: 'Let Wally choose.' }, ...(styles.data ?? [])]

  return (
    <fieldset disabled={disabled} className="min-w-0 text-left">
      <legend className="sr-only">Visual style</legend>
      <div className="mb-2 flex items-center justify-between gap-3">
        <p aria-hidden="true" className="text-sm font-semibold text-clay-900">Visual style</p>
        {value && (
          <button type="button" onClick={() => onChange(null)}
            className="text-xs font-medium text-clay-700 underline decoration-[#b88c69] underline-offset-4 disabled:opacity-50">
            Clear style
          </button>
        )}
      </div>
      <div className="flex snap-x gap-2 overflow-x-auto px-0.5 py-1 sm:gap-2.5">
        {choices.map((style) => (
          <label key={style.id} className="relative w-[7.5rem] shrink-0 snap-start cursor-pointer has-[:disabled]:cursor-default">
            <input type="radio" name={id} checked={value === style.id} onChange={() => onChange(style.id)}
              className="peer sr-only" />
            <span className="block h-full overflow-hidden rounded-xl border border-[#e5ceba] bg-[#fffaf4] transition-colors
              hover:border-[#b7825b] peer-checked:border-[#935b36] peer-checked:bg-[#f6e4d3]
              peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-1 peer-focus-visible:outline-[#935b36]">
              {style.id === 'auto' ? (
                <span aria-hidden="true" className="grid h-[68px] place-items-center bg-[#efdbc6] text-[#85512e]">
                  <svg viewBox="0 0 24 24" className="h-6 w-6" fill="none" stroke="currentColor" strokeWidth="1.4">
                    <path d="M10 3c1 5 2 7 7 8-5 1-6 3-7 8-1-5-3-7-8-8 5-1 7-3 8-8ZM19 3v6m-3-3h6m-4 8v6m-3-3h6" />
                  </svg>
                </span>
              ) : (
                // eslint-disable-next-line @next/next/no-img-element
                <img src={`/styles/${style.id}.webp`} width={240} height={136} alt=""
                  className="block h-[68px] w-full object-cover" loading="lazy" />
              )}
              <span className="block px-2 pb-2 pt-1.5">
                <span className="block text-xs font-semibold leading-4 text-clay-900">{style.name}</span>
                <span className="mt-0.5 block text-[10px] leading-3.5 text-clay-800">{style.description}</span>
              </span>
            </span>
          </label>
        ))}
      </div>
      {styles.isError && (
        <button type="button" className="mt-2 text-xs text-clay-800 underline" onClick={() => void styles.refetch()}>
          Reload style presets
        </button>
      )}
    </fieldset>
  )
}
