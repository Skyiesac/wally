'use client'

import { useEffect, useRef, useState, type PointerEvent, type ReactNode, type RefObject } from 'react'
import { ASSET_DRAG_TYPE, type VisualOperation, type VisualProperty, type VisualWidget } from '@/lib/api/types'
import { canEdit, components, findDrop, hitWidgets, type DragItem, type Drop, type Point, type Rect, type WidgetBox } from './visualLayout'

export type VisualControls = {
  enabled: boolean
  disabled: boolean
  widgets: Record<string, VisualWidget>
  selectedId?: string
  onSelect: (id?: string) => void
  onChange: (operation: VisualOperation) => void
  onSource: (path: string) => void
  onPrompt: (id: string, widget: VisualWidget, repeated: boolean, useSite?: string) => void
}

type PointerDrag = {
  start: Point
  item: WidgetBox
  kind: 'move' | 'resize'
  active: boolean
}

const button = 'rounded-md border border-[#dec2a9] bg-[#fffaf4] px-2 py-1 text-xs font-medium text-clay-900 hover:bg-white disabled:opacity-45'
const input = 'min-w-0 w-full rounded-md border border-[#dec2a9] bg-[#fffaf4] px-2 py-1 text-sm text-clay-900'

function rectStyle(rect: Rect) {
  return { left: rect.x, top: rect.y, width: rect.width, height: rect.height }
}

function PropertyInput({ field, disabled, onApply }: {
  field: VisualProperty
  disabled: boolean
  onApply: (value: string) => void
}) {
  const [value, setValue] = useState(field.value)
  const apply = () => {
    if (value !== field.value && (!field.options || value)) onApply(value)
  }
  return (
    <form onSubmit={(event) => { event.preventDefault(); apply() }} className="space-y-1">
      <label className="block text-xs text-clay-900">
        {field.label}
        {field.options ? (
          <select className={input} value={value} disabled={disabled} onChange={(event) => setValue(event.target.value)}>
            <option value="">Default</option>
            {field.options.map((option) => <option key={option}>{option}</option>)}
          </select>
        ) : (
          <input className={input} value={value} disabled={disabled} maxLength={10000}
            placeholder={field.label.toLowerCase().includes('color') ? '#RRGGBB' : undefined}
            onChange={(event) => setValue(event.target.value)} />
        )}
      </label>
      {value !== field.value && (
        <button className={button} disabled={disabled || (!!field.options && !value)}>Apply {field.label.toLowerCase()}</button>
      )}
    </form>
  )
}

function readBoxes(value: unknown, widgets: Record<string, VisualWidget>): WidgetBox[] {
  if (!Array.isArray(value)) return []
  return value.slice(0, 5000).filter((box): box is WidgetBox =>
    box && typeof box.id === 'string' && Object.prototype.hasOwnProperty.call(widgets, box.id) &&
    [box.instance, box.depth, box.x, box.y, box.width, box.height].every(Number.isFinite) &&
    box.width > 0 && box.height > 0)
}

export function VisualPreviewEditor({
  iframe, controls, interactive, frame,
}: {
  iframe: RefObject<HTMLIFrameElement>
  controls: VisualControls
  interactive: boolean
  frame: (overlay?: ReactNode) => ReactNode
}) {
  const [libraryOpen, setLibraryOpen] = useState(true)
  const [propertiesOpen, setPropertiesOpen] = useState(true)
  const [boxes, setBoxes] = useState<WidgetBox[]>([])
  const [instance, setInstance] = useState<number>()
  const [hover, setHover] = useState<WidgetBox>()
  const [drop, setDrop] = useState<Drop>()
  const [assetHover, setAssetHover] = useState<WidgetBox>()
  const [resize, setResize] = useState<Rect>()
  const [component, setComponent] = useState<string>()
  const pointer = useRef<PointerDrag>()
  const surface = useRef<HTMLDivElement>(null)
  const nativeDrag = useRef<string>()
  const { enabled, widgets, selectedId, disabled, onSelect, onChange, onSource, onPrompt } = controls

  useEffect(() => {
    if (!enabled || !interactive) return
    const windowInFrame = iframe.current?.contentWindow
    const receive = (event: MessageEvent) => {
      if (event.source === windowInFrame && event.data?.type === 'wally-visual-geometry') {
        setBoxes(readBoxes(event.data.boxes, widgets))
      }
    }
    const overlay = surface.current
    const scroll = (event: WheelEvent) => {
      const rect = overlay?.getBoundingClientRect()
      if (!rect || event.ctrlKey || event.metaKey) return
      event.preventDefault()
      windowInFrame?.postMessage({
        type: 'wally-visual-wheel', x: event.clientX - rect.left, y: event.clientY - rect.top,
        dx: event.deltaX, dy: event.deltaY, mode: event.deltaMode,
      }, '*')
    }
    window.addEventListener('message', receive)
    overlay?.addEventListener('wheel', scroll, { passive: false })
    windowInFrame?.postMessage({ type: 'wally-visual-mode', enabled: true }, '*')
    return () => {
      window.removeEventListener('message', receive)
      overlay?.removeEventListener('wheel', scroll)
      windowInFrame?.postMessage({ type: 'wally-visual-mode', enabled: false }, '*')
    }
  }, [iframe, enabled, interactive, widgets])

  const selected = boxes.find((box) => box.id === selectedId && box.instance === instance) ??
    boxes.find((box) => box.id === selectedId)
  const metadata = selected && widgets[selected.id]
  const parent = selected && boxes.find((box) => box.instance === selected.parent)
  const screen = boxes.filter((box) => widgets[box.id]?.type === 'Scaffold')
    .sort((a, b) => b.width * b.height - a.width * a.height)[0]
  const layoutParent = metadata?.parent ? widgets[metadata.parent] : undefined
  const editable = !!selected && canEdit(selected, boxes, widgets)
  let editableParent = !editable ? parent : undefined
  while (editableParent) {
    const candidate = widgets[editableParent.id]
    if (canEdit(editableParent, boxes, widgets) &&
        (candidate.properties.length || candidate.layout || candidate.emptySlot || candidate.move)) break
    const ancestor = editableParent
    editableParent = boxes.find((box) => box.instance === ancestor.parent && box.depth < ancestor.depth)
  }
  const resizable = !!metadata?.properties.some((property) => property.id === 'width') &&
    metadata.properties.some((property) => property.id === 'height')

  function point(event: { clientX: number; clientY: number }) {
    const rect = surface.current!.getBoundingClientRect()
    return { x: event.clientX - rect.left, y: event.clientY - rect.top }
  }

  function select(box?: WidgetBox) {
    setInstance(box?.instance)
    onSelect(box?.id)
    if (box) setPropertiesOpen(true)
  }

  function promptFor(box: WidgetBox, widget: VisualWidget) {
    const repeated = boxes.filter((candidate) => candidate.id === box.id).length > 1
    let caller = boxes.find((candidate) => candidate.instance === box.parent)
    while (caller) {
      const site = widgets[caller.id]
      if (site.custom && site.type === widget.component && boxes.filter((candidate) => candidate.id === caller?.id).length === 1) {
        onPrompt(box.id, widget, repeated, caller.id)
        return
      }
      const current = caller
      caller = boxes.find((candidate) => candidate.instance === current.parent && candidate.depth < current.depth)
    }
    onPrompt(box.id, widget, repeated)
  }

  function assetTarget(at: Point, font?: boolean) {
    return hitWidgets(boxes, at).find((box) => {
      const widget = widgets[box.id]
      const canApplyFont = widget.acceptsFont ?? (widget.type === 'Text' && !widget.constant)
      const canApplyImage = widget.acceptsImage ?? (['Image', 'SvgPicture', 'Icon'].includes(widget.type) && !widget.constant)
      return ((font !== false && canApplyFont) || (font !== true && canApplyImage)) && canEdit(box, boxes, widgets)
    })
  }

  function target(at: Point, item: DragItem) {
    return findDrop(boxes, widgets, at, item)
  }

  function insert(name: string, at: Point) {
    const next = target(at, { component: name })
    if (next) {
      onChange({ operation: 'insert', component: name, target: next.target, index: next.index })
      setComponent(undefined)
    }
  }

  function startResize(event: PointerEvent<HTMLButtonElement>) {
    if (!selected || disabled || !editable) return
    event.stopPropagation()
    surface.current?.setPointerCapture(event.pointerId)
    pointer.current = { start: point(event), item: selected, active: false, kind: 'resize' }
  }

  function resizeBounds(drag: PointerDrag, at: Point) {
    return {
      x: drag.item.x, y: drag.item.y,
      width: Math.max(1, Math.round(drag.item.width + at.x - drag.start.x)),
      height: Math.max(1, Math.round(drag.item.height + at.y - drag.start.y)),
    }
  }

  function clearPointer() {
    pointer.current = undefined
    setResize(undefined)
    setDrop(undefined)
  }

  const overlay = (
    <div ref={surface} className="absolute inset-0 z-10 touch-none select-none" tabIndex={0}
      aria-label="Select or drag a Flutter widget" style={{ cursor: component ? 'copy' : drop ? 'grabbing' : 'default' }}
      onKeyDown={(event) => {
        if (event.key === 'Escape') {
          event.stopPropagation()
          setComponent(undefined)
          select()
          clearPointer()
        }
      }}
      onPointerDown={(event) => {
        if (event.button !== 0 || disabled || component) return
        const at = point(event)
        const hits = hitWidgets(boxes, at)
        const box = selected && hits.includes(selected) ? selected : hits[0]
        if (!box || !widgets[box.id].move || !canEdit(box, boxes, widgets)) return
        pointer.current = { start: at, item: box, kind: 'move', active: false }
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onPointerMove={(event) => {
        const at = point(event)
        const drag = pointer.current
        if (disabled) return
        if (drag && (drag.active || Math.hypot(at.x - drag.start.x, at.y - drag.start.y) > 5)) {
          if (!drag.active) select(drag.item)
          drag.active = true
          if (drag.kind === 'resize') setResize(resizeBounds(drag, at))
          else setDrop(target(at, { widget: drag.item }))
        } else if (component) {
          setDrop(target(at, { component }))
        } else {
          setHover(hitWidgets(boxes, at)[0])
        }
      }}
      onPointerUp={(event) => {
        if (event.button !== 0 || disabled) { clearPointer(); return }
        const at = point(event)
        const drag = pointer.current
        if (drag?.active && drag.kind === 'resize') {
          const size = resizeBounds(drag, at)
          onChange({ operation: 'resize', widget: drag.item.id, width: String(size.width), height: String(size.height) })
        } else if (drag?.active) {
          const next = target(at, { widget: drag.item })
          if (next) onChange({ operation: 'move', widget: drag.item.id, target: next.target, index: next.index })
        } else if (component) insert(component, at)
        else {
          const hits = hitWidgets(boxes, at)
          const previous = hits.findIndex((box) => box.instance === selected?.instance)
          const background = selected && hits.length === 1 && widgets[hits[0].id].type === 'Scaffold' && previous < 0
          select(event.altKey && previous >= 0 ? hits[previous + 1] : background ? undefined : hits[0])
        }
        clearPointer()
      }}
      onPointerCancel={clearPointer}
      onLostPointerCapture={clearPointer}
      onPointerLeave={() => {
        setHover(undefined)
        if (!pointer.current) setDrop(undefined)
      }}
      onDragOver={(event) => {
        if (!disabled && event.dataTransfer.types.includes(ASSET_DRAG_TYPE)) {
          event.preventDefault()
          const box = assetTarget(point(event))
          event.dataTransfer.dropEffect = box ? 'copy' : 'none'
          setAssetHover(box)
          return
        }
        const name = nativeDrag.current
        if (!name || disabled) return
        event.preventDefault()
        const next = target(point(event), { component: name })
        event.dataTransfer.dropEffect = next ? 'copy' : 'none'
        setDrop(next)
      }}
      onDragLeave={() => { setDrop(undefined); setAssetHover(undefined) }}
      onDrop={(event) => {
        const name = nativeDrag.current
        event.preventDefault()
        const data = event.dataTransfer.getData(ASSET_DRAG_TYPE)
        if (data && !disabled) {
          try {
            const asset = JSON.parse(data)
            const box = assetTarget(point(event), asset.font)
            if (box && typeof asset.id === 'string') {
              select(box)
              onChange({ operation: 'asset', widget: box.id, asset_id: asset.id })
            }
          } catch {
            // Ignore drags without Wally asset data.
          }
        }
        setAssetHover(undefined)
        if (name && !disabled) insert(name, point(event))
        setDrop(undefined)
      }}>
      {!selected && hover && !drop && (
        <div className="pointer-events-none absolute outline outline-1 outline-[#bd8662]/70" style={rectStyle(hover)} />
      )}
      {assetHover && (
        <div className="pointer-events-none absolute rounded-sm outline outline-2 outline-[#a86e45]" style={rectStyle(assetHover)} />
      )}
      {selected && metadata && (
        <div role="toolbar" aria-label="Selected widget"
          className="absolute z-20 flex max-w-full items-center gap-1 whitespace-nowrap rounded-lg border border-[#dec2a9] bg-[#fffaf4] p-1 text-xs text-clay-900 shadow-sm"
          style={{ left: Math.max(0, Math.min(selected.x, (surface.current?.clientWidth ?? 320) - 265)),
            top: selected.y >= 38 ? selected.y - 36 : Math.min(selected.y + selected.height + 3, (surface.current?.clientHeight ?? 650) - 34) }}
          onPointerDown={(event) => event.stopPropagation()} onPointerUp={(event) => event.stopPropagation()}>
          <span className="max-w-20 truncate px-1" title={metadata.type}>{metadata.type}</span>
          <button type="button" disabled={disabled} className={button}
            onClick={() => promptFor(selected, metadata)}>
            Edit with AI
          </button>
          {parent && <button type="button" className={button} onClick={() => select(parent)}>Parent</button>}
          <button type="button" className={button} aria-label="Clear selection" onClick={() => select()}>×</button>
        </div>
      )}
      {selected && (
        <div className="pointer-events-none absolute outline outline-1 outline-[#a96c47]" style={rectStyle(resize ?? selected)}>
          {resizable && editable && !disabled && (
            <button type="button" aria-label="Drag to resize" title="Drag to resize"
              onPointerDown={startResize}
              className="pointer-events-auto absolute bottom-0 right-0 h-3 w-3 cursor-nwse-resize border border-white bg-[#a96c47]" />
          )}
        </div>
      )}
      {drop && <div className="pointer-events-none absolute bg-[#a96c47]/20 outline outline-1 outline-[#a96c47]" style={rectStyle(drop.indicator)} />}
    </div>
  )

  return (
    <div className={enabled ? `mx-auto grid max-w-5xl items-start gap-3 ${
      libraryOpen || propertiesOpen ? 'xl:grid-cols-[minmax(0,1fr)_minmax(10rem,12rem)]' : ''
    }` : undefined}>
      <div className="min-w-0">{frame(enabled ? overlay : undefined)}</div>
      {enabled && <aside aria-label="Visual editing tools"
        className={`rounded-lg border border-[#e7cdb7] bg-[#fff7ee] p-3 text-left ${
          libraryOpen || propertiesOpen ? 'space-y-3' : 'mx-auto flex w-fit gap-4 [&_button]:gap-2'
        }`}>
        <section>
          <button type="button" aria-expanded={propertiesOpen} onClick={() => setPropertiesOpen(!propertiesOpen)}
            className="flex w-full justify-between text-sm font-semibold text-clay-900">
            Properties <span aria-hidden>{propertiesOpen ? '−' : '+'}</span>
          </button>
          {screen && selected?.id !== screen.id && (
            <button type="button" className={`${button} mt-1`} onClick={() => select(screen)}>Select screen</button>
          )}
          {propertiesOpen && (
            <div className="mt-2 space-y-2" key={selected?.id}>
              {selected && metadata ? (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-1.5">
                    <strong className="text-xs">{metadata.type}</strong>
                    <button type="button" className="text-xs underline" onClick={() => select()}>Deselect</button>
                  </div>
                  <button type="button" title={metadata.path} className="block max-w-full truncate text-left font-mono text-[11px] underline"
                    onClick={() => onSource(metadata.path)}>
                    {metadata.path}:{metadata.line}
                  </button>
                  <div className="flex flex-wrap gap-1">
                    {editableParent ? (
                      <button type="button" className={button} onClick={() => select(editableParent)}>Edit parent</button>
                    ) : parent && <button type="button" className={button} onClick={() => select(parent)}>Parent</button>}
                    {editable && metadata.move && metadata.parent && layoutParent?.layout && metadata.position > 0 && (
                      <button type="button" className={button} disabled={disabled} onClick={() => onChange({
                        operation: 'move', widget: selected.id, target: metadata.parent!, index: metadata.position - 1,
                      })}>Move earlier</button>
                    )}
                    {editable && metadata.move && metadata.parent && layoutParent?.layout &&
                      metadata.position >= 0 && metadata.position < (layoutParent.count ?? 0) - 1 && (
                      <button type="button" className={button} disabled={disabled} onClick={() => onChange({
                        operation: 'move', widget: selected.id, target: metadata.parent!, index: metadata.position + 2,
                      })}>Move later</button>
                    )}
                    {editable && metadata.duplicate && <button type="button" className={button} disabled={disabled}
                      onClick={() => onChange({ operation: 'duplicate', widget: selected.id })}>Duplicate</button>}
                    {editable && metadata.delete && <button type="button" className={button} disabled={disabled}
                      onClick={() => onChange({ operation: 'delete', widget: selected.id })}>Delete</button>}
                  </div>
                  {editable && metadata.properties.map((field) => (
                    <PropertyInput key={field.id + field.value} field={field} disabled={disabled}
                      onApply={(value) => onChange({ operation: 'property', widget: selected.id, property: field.id, value })} />
                  ))}
                  {!editable && (
                    <p className="text-xs">
                      {metadata.editable
                        ? 'Several visible widgets share this Dart definition. Open Code to edit them together.'
                        : 'This widget comes from a runtime builder. Open Code to edit its definition.'}
                    </p>
                  )}
                </>
              ) : <p className="text-xs">Select a widget in the preview.</p>}
            </div>
          )}
        </section>
        <section className={libraryOpen || propertiesOpen ? 'border-t border-[#ead3bd] pt-2' : undefined}>
          <button type="button" aria-expanded={libraryOpen} onClick={() => setLibraryOpen(!libraryOpen)}
            className="flex w-full justify-between text-sm font-semibold text-clay-900">
            Components <span aria-hidden>{libraryOpen ? '−' : '+'}</span>
          </button>
          {libraryOpen && (
            <div className="mt-2 space-y-2">
              <p className="text-xs">{component ? `Choose a layout for ${component}.` : 'Drag a component or click to place it.'}</p>
              <div className="flex flex-wrap gap-1">
                {components.map((name) => (
                  <button key={name} type="button" draggable={!disabled} aria-pressed={component === name}
                    disabled={disabled} className={`${button} aria-pressed:bg-[#eed5bd]`}
                    onClick={() => { setComponent(component === name ? undefined : name); setDrop(undefined) }}
                    onDragStart={(event) => {
                      nativeDrag.current = name
                      setComponent(undefined)
                      event.dataTransfer.setData('text/plain', name)
                      event.dataTransfer.effectAllowed = 'copy'
                    }}
                    onDragEnd={() => { nativeDrag.current = undefined; setDrop(undefined) }}>
                    {name}
                  </button>
                ))}
              </div>
            </div>
          )}
        </section>
      </aside>}
    </div>
  )
}
