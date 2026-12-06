import 'dart:js_interop';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

@JS()
external set wallyPreviewTextCommand(JSFunction callback);

@JS()
external void wallyPreviewTextChanged(int start, String value);

final _editor = _TextEditor();

class _TextEditor extends ChangeNotifier {
  _TextEditor() {
    wallyPreviewTextCommand = command.toJS;
  }

  bool enabled = false;
  BuildContext? active;
  int? activeId;
  String? beforeEdit;
  final values = <int, String>{};
  final history = <(int, String)>[];

  void select(BuildContext context, int id, String text) {
    finish();
    active = context;
    activeId = id;
    beforeEdit = text;
    notifyListeners();
  }

  void change(int id, String value) {
    values[id] = value;
    wallyPreviewTextChanged(id, value);
    notifyListeners();
  }

  void finish() {
    final id = activeId;
    final before = beforeEdit;
    if (id != null &&
        before != null &&
        values.containsKey(id) &&
        values[id] != before) {
      history.add((id, before));
    }
    active = null;
    activeId = null;
    beforeEdit = null;
    notifyListeners();
  }

  void cancel() {
    final id = activeId;
    final before = beforeEdit;
    if (id != null && before != null) change(id, before);
    finish();
  }

  void command(String command) {
    switch (command) {
      case 'enable':
        enabled = true;
        notifyListeners();
      case 'disable':
        enabled = false;
        finish();
      case 'cancel':
        cancel();
      case 'undo':
        finish();
        if (history.isNotEmpty) {
          final (id, value) = history.removeLast();
          change(id, value);
        }
    }
  }
}

class PreviewText extends Text {
  const PreviewText(
    this.sourceId,
    super.data, {
    super.key,
    super.style,
    super.strutStyle,
    super.textAlign,
    super.textDirection,
    super.locale,
    super.softWrap,
    super.overflow,
    super.textScaleFactor,
    super.textScaler,
    super.maxLines,
    super.semanticsLabel,
    super.semanticsIdentifier,
    super.textWidthBasis,
    super.textHeightBehavior,
    super.selectionColor,
  });

  final int sourceId;

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: _editor,
      builder: (textContext, _) {
        final updated = _editor.values[sourceId];
        final value = updated ?? data!;
        if (identical(_editor.active, context)) {
          return _InlineEditor(text: this, value: value);
        }
        final child = updated == null || value == data
            ? super.build(textContext)
            : Text(
                value,
                style: style,
                strutStyle: strutStyle,
                textAlign: textAlign,
                textDirection: textDirection,
                locale: locale,
                softWrap: softWrap,
                overflow: overflow,
                textScaleFactor: textScaleFactor,
                textScaler: textScaler,
                maxLines: maxLines,
                semanticsLabel: semanticsLabel,
                semanticsIdentifier: semanticsIdentifier,
                textWidthBasis: textWidthBasis,
                textHeightBehavior: textHeightBehavior,
                selectionColor: selectionColor,
              );
        if (!_editor.enabled) return child;
        return MouseRegion(
          cursor: SystemMouseCursors.text,
          child: GestureDetector(
            behavior: HitTestBehavior.opaque,
            onTap: () => _editor.select(context, sourceId, value),
            child: child,
          ),
        );
      },
    );
  }
}

class _InlineEditor extends StatefulWidget {
  const _InlineEditor({required this.text, required this.value});

  final PreviewText text;
  final String value;

  @override
  State<_InlineEditor> createState() => _InlineEditorState();
}

class _InlineEditorState extends State<_InlineEditor> {
  late final controller = TextEditingController(text: widget.value);
  final focusNode = FocusNode();

  @override
  void dispose() {
    controller.dispose();
    focusNode.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final text = widget.text;
    final colors = Theme.of(context).colorScheme;
    return CallbackShortcuts(
      bindings: {
        const SingleActivator(LogicalKeyboardKey.escape): _editor.cancel,
      },
      child: IntrinsicWidth(
        child: ConstrainedBox(
          constraints: const BoxConstraints(minWidth: 40),
          child: EditableText(
            controller: controller,
            focusNode: focusNode,
            style: DefaultTextStyle.of(context).style.merge(text.style),
            cursorColor: colors.primary,
            backgroundCursorColor: colors.outline,
            autofocus: true,
            maxLines: text.maxLines == 1 ? 1 : null,
            textAlign: text.textAlign ?? TextAlign.start,
            textDirection: text.textDirection,
            textScaler: text.textScaler,
            strutStyle: text.strutStyle,
            onChanged: (value) => _editor.change(text.sourceId, value),
            onSubmitted: (_) => _editor.finish(),
            onTapOutside: (_) => _editor.finish(),
          ),
        ),
      ),
    );
  }
}
