import 'dart:convert';
import 'dart:io';

import 'package:analyzer/dart/analysis/analysis_context_collection.dart';
import 'package:analyzer/dart/analysis/results.dart';
import 'package:analyzer/dart/ast/ast.dart';
import 'package:analyzer/dart/ast/visitor.dart';

Future<void> main(List<String> args) async {
  final (project, sdk, template) = (args[0], args[1], args[2]);
  final source = File('$project/.wally-source').readAsStringSync();
  final generated = File('$project/lib/generated_app.dart').readAsStringSync();
  final start = File(template).readAsStringSync().indexOf('{{GENERATED_CODE}}');
  // Map only when the actual staged widget contains the browser's exact source.
  if (start < 0 || !generated.startsWith(source, start)) return;

  final contexts = AnalysisContextCollection(
    includedPaths: [project],
    sdkPath: '$sdk/bin/cache/dart-sdk',
  );
  final path = '$project/lib/generated_app.dart';
  final result = await contexts
      .contextFor(path)
      .currentSession
      .getResolvedUnit(path);
  if (result is! ResolvedUnitResult) return;

  final visitor = _TextLiterals(start, start + source.length);
  result.unit.accept(visitor);
  if (visitor.ranges.isEmpty) return;

  final edits = visitor.edits..sort((a, b) => b.start.compareTo(a.start));
  var instrumented = generated;
  for (final edit in edits) {
    instrumented = instrumented.replaceRange(edit.start, edit.end, edit.code);
  }
  File('$project/.wally-instrumented').writeAsStringSync(
    "import 'wally_preview_text.dart' as _wallyPreview;\n$instrumented",
  );
  File(
    '$project/.wally-text-ranges',
  ).writeAsStringSync(jsonEncode(visitor.ranges));
}

class _TextLiterals extends RecursiveAstVisitor<void> {
  _TextLiterals(this.start, this.end);

  final int start;
  final int end;
  final ranges = <Map<String, Object>>[];
  final edits = <({int start, int end, String code})>[];

  @override
  void visitInstanceCreationExpression(InstanceCreationExpression node) {
    super.visitInstanceCreationExpression(node);
    final constructor = node.constructorName;
    final widget = constructor.element?.enclosingElement;
    if (constructor.name != null ||
        constructor.type.toSource() != 'Text' ||
        widget?.name != 'Text' ||
        widget?.library.uri.toString() !=
            'package:flutter/src/widgets/text.dart') {
      return;
    }

    final arguments = node.argumentList.arguments;
    final literal = arguments.firstOrNull;
    if (literal is! SimpleStringLiteral ||
        constructor.offset < start ||
        node.end > end ||
        !RegExp(r"""^['"]""").hasMatch(literal.literal.lexeme) ||
        literal.contentsOffset != literal.offset + 1) {
      return;
    }

    final id = literal.offset - start;
    ranges.add({
      'start': id,
      'end': literal.end - start,
      'value': literal.value,
    });
    edits.add((
      start: constructor.offset,
      end: constructor.end,
      code: '_wallyPreview.PreviewText',
    ));
    edits.add((start: literal.offset, end: literal.offset, code: '$id, '));
  }
}
