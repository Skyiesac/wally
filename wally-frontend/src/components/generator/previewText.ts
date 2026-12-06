import type { PreviewTextRange } from '@/lib/api/types'

export type PreviewTextEdit = PreviewTextRange & { replacement: string }

export function applyPreviewTextEdits(source: string, edits: PreviewTextEdit[]): string {
  let updated = source
  // These offsets refer to the original source. Apply from the end so earlier
  // offsets stay valid even when an edit changes the length of its literal.
  for (const edit of [...edits].sort((a, b) => b.start - a.start)) {
    if (edit.value === edit.replacement) continue
    const quote = source[edit.start]
    if ((quote !== "'" && quote !== '"') || source[edit.end - 1] !== quote) continue
    const escaped = Array.from(edit.replacement, (character) => {
      if (character === quote || character === '\\' || character === '$') return '\\' + character
      const unit = character.charCodeAt(0)
      if (character.length === 1 &&
          (unit < 32 || (unit >= 0x7f && unit <= 0x9f) ||
           unit === 0x2028 || unit === 0x2029 || (unit >= 0xd800 && unit <= 0xdfff))) {
        return '\\u' + unit.toString(16).padStart(4, '0')
      }
      return character
    }).join('')
    updated = updated.slice(0, edit.start) + quote + escaped + quote + updated.slice(edit.end)
  }
  return updated
}
