import 'dart:async';
import 'dart:convert';
import 'dart:js_interop';

import 'package:flutter/rendering.dart';
import 'package:flutter/widgets.dart';

@JS()
external set wallyVisualMode(JSFunction callback);

@JS()
external void wallyVisualGeometry(String geometry);

final _boxes = <_ProbeBox>{};
Timer? _timer;
String? _previous;
int _serial = 0;
bool _initialized = false;

void _enable(bool enabled) {
  _timer?.cancel();
  _previous = null;
  if (enabled) {
    _report();
    _timer = Timer.periodic(
      const Duration(milliseconds: 120),
      (_) => _report(),
    );
  }
}

void _report() {
  final bounds = <Map<String, Object>>[];
  for (final box in _boxes) {
    if (!box.hasSize || (box.size.isEmpty && !box.empty)) continue;
    var rect = MatrixUtils.transformRect(
      box.getTransformTo(null),
      Rect.fromLTWH(
        0,
        0,
        box.empty && box.size.width == 0 ? 8 : box.size.width,
        box.empty && box.size.height == 0 ? 8 : box.size.height,
      ),
    );
    var depth = 0;
    int? parent;
    RenderObject child = box;
    for (
      var ancestor = box.parent;
      ancestor != null;
      ancestor = ancestor.parent
    ) {
      depth++;
      if (ancestor is _ProbeBox) parent ??= ancestor.instance;
      // Inactive navigator routes and clipped viewport children can be attached.
      if (!ancestor.paintsChild(child)) {
        rect = Rect.zero;
        break;
      }
      final clip = ancestor.describeApproximatePaintClip(child);
      if (clip != null) {
        rect = rect.intersect(
          MatrixUtils.transformRect(ancestor.getTransformTo(null), clip),
        );
        if (rect.isEmpty) break;
      }
      child = ancestor;
    }
    if (!rect.isFinite || rect.isEmpty) continue;
    bounds.add({
      'id': box.id,
      'instance': box.instance,
      if (parent != null) 'parent': parent,
      'depth': depth,
      'x': rect.left,
      'y': rect.top,
      'width': rect.width,
      'height': rect.height,
    });
  }
  final value = jsonEncode(bounds);
  if (value != _previous) {
    _previous = value;
    wallyVisualGeometry(value);
  }
}

class Probe extends SingleChildRenderObjectWidget {
  const Probe(this.id, {required this.empty, required Widget super.child});

  final String id;
  final bool empty;

  @override
  RenderObject createRenderObject(BuildContext context) => _ProbeBox(id, empty);

  @override
  void updateRenderObject(
    BuildContext context,
    covariant _ProbeBox renderObject,
  ) {
    renderObject
      ..id = id
      ..empty = empty;
  }
}

class _ProbeBox extends RenderProxyBox {
  _ProbeBox(this.id, this.empty);

  String id;
  bool empty;
  final instance = _serial++;

  @override
  void attach(PipelineOwner owner) {
    super.attach(owner);
    _boxes.add(this);
    if (!_initialized) {
      _initialized = true;
      wallyVisualMode = _enable.toJS;
    }
  }

  @override
  void detach() {
    _boxes.remove(this);
    super.detach();
  }
}
