import type { VisualWidget } from '@/lib/api/types'

export const components = [
  'Text', 'Button', 'Image', 'Icon', 'Text field', 'Container', 'Card',
  'Row', 'Column', 'Stack', 'Divider', 'Checkbox', 'Switch', 'List',
]

export type Point = { x: number; y: number }
export type Rect = Point & { width: number; height: number }
export type WidgetBox = Rect & { id: string; instance: number; parent?: number; depth: number }
export type Drop = { target: string; index: number; indicator: Rect }
export type DragItem = { component: string } | { widget: WidgetBox }

export function hitWidgets(boxes: WidgetBox[], point: Point) {
  return boxes.filter((box) => point.x >= box.x && point.x <= box.x + box.width &&
    point.y >= box.y && point.y <= box.y + box.height)
    .sort((a, b) => b.depth - a.depth || b.instance - a.instance)
}

export function canEdit(box: WidgetBox, boxes: WidgetBox[], widgets: Record<string, VisualWidget>) {
  return widgets[box.id]?.editable && boxes.filter((other) => other.id === box.id).length === 1
}

export function findDrop(
  boxes: WidgetBox[], widgets: Record<string, VisualWidget>, point: Point, item: DragItem,
): Drop | undefined {
  const source = 'widget' in item ? widgets[item.widget.id] : undefined
  const targets = hitWidgets(boxes, point)
  if ('widget' in item && targets.some((box) => box.instance === item.widget.instance)) return

  for (const box of targets) {
    const target = widgets[box.id]
    if (!canEdit(box, boxes, widgets) || (!target.layout && !target.emptySlot)) continue
    if (source && (source.path !== target.path || source.scope !== target.scope ||
        (target.constant && !source.canBeConst))) continue
    if ('component' in item && (!target.insert || (target.constant && ['Button', 'Container', 'List'].includes(item.component)))) continue

    if (target.emptySlot) return { target: box.id, index: 0, indicator: box }
    const horizontal = target.layout === 'horizontal'
    const siblings = boxes.filter((child) => child.parent === box.instance &&
      widgets[child.id]?.parent === box.id && widgets[child.id].position >= 0)
      .sort((a, b) => widgets[a.id].position - widgets[b.id].position)
    if (target.layout === 'stack' || siblings.length === 0) {
      const index = target.count ?? 0
      if (source?.parent === box.id && source.position + 1 === index) continue
      return { target: box.id, index, indicator: box }
    }
    const axis = horizontal ? 'x' : 'y'
    const size = horizontal ? 'width' : 'height'
    const last = siblings[siblings.length - 1]
    const reversed = siblings[0][axis] > last[axis]
    const next = siblings.find((sibling) => {
      const midpoint = sibling[axis] + sibling[size] / 2
      return reversed ? point[axis] > midpoint : point[axis] < midpoint
    })
    const index = next ? widgets[next.id].position : widgets[last.id].position + 1
    if (source?.parent === box.id && (source.position === index || source.position + 1 === index)) continue

    const edge = next
      ? next[axis] + (reversed ? next[size] : 0)
      : last[axis] + (reversed ? 0 : last[size])
    const position = Math.max(box[axis], Math.min(edge, box[axis] + box[size] - 2))
    const indicator = horizontal
      ? { x: position, y: box.y, width: 2, height: box.height }
      : { x: box.x, y: position, width: box.width, height: 2 }
    return { target: box.id, index, indicator }
  }
}
