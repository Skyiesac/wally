import 'dart:convert';
import 'dart:io';

import 'package:analyzer/dart/analysis/results.dart';
import 'package:analyzer/dart/ast/ast.dart';
import 'package:analyzer/dart/element/element.dart';
import 'package:analyzer/dart/element/type.dart';
import 'package:analyzer/dart/ast/visitor.dart';
import 'package:analyzer/src/dart/analysis/analysis_context_collection.dart';
import 'package:analyzer/src/dart/analysis/file_byte_store.dart';
import 'package:crypto/crypto.dart';

import 'visual_widget_properties.dart';

const library = {
  'Text': "Text('Text')",
  'Button': "ElevatedButton(onPressed: () {}, child: const Text('Button'))",
  'Image':
      "Image(image: NetworkImage('https://flutter.github.io/assets-for-api-docs/assets/widgets/owl.jpg'), width: 96, height: 96)",
  'Icon': 'Icon(Icons.star_outline)',
  'Text field': "TextField(decoration: InputDecoration(labelText: 'Label'))",
  'Container': 'Container(width: 100, height: 60)',
  'Card': 'Card(child: SizedBox(width: 100, height: 60))',
  'Row': "Row(children: <Widget>[Text('Text')])",
  'Column': "Column(children: <Widget>[Text('Text')])",
  'Stack': "Stack(children: <Widget>[Text('Text')])",
  'Divider': 'Divider()',
  'Checkbox': 'Checkbox(value: false, onChanged: null)',
  'Switch': 'Switch(value: false, onChanged: null)',
  'List':
      "ListView(shrinkWrap: true, primary: false, children: <Widget>[Text('Item')])",
};

const nonConstantComponents = {'Button', 'Container', 'List'};

const multi = {'Row', 'Column', 'Flex', 'Wrap', 'Stack', 'ListView'};
const single = {
  'Align': 'child',
  'Center': 'child',
  'Container': 'child',
  'Card': 'child',
  'SizedBox': 'child',
  'Scaffold': 'body',
};
final supported = {
  ...multi,
  ...single.keys,
  'Padding',
  'Text',
  'ElevatedButton',
  'TextButton',
  'OutlinedButton',
  'FilledButton',
  'IconButton',
  'Image',
  'Icon',
  'TextField',
  'Divider',
  'Checkbox',
  'Switch',
  'AppBar',
  'SafeArea',
  'Expanded',
  'Flexible',
  'Positioned',
  'DecoratedBox',
  'ColoredBox',
  'SingleChildScrollView',
  'GestureDetector',
  'ListTile',
  'Material',
};
// ParentDataWidget constructors must keep their original render parent.
const parentData = {'Expanded', 'Flexible', 'Positioned'};

Future<void> main(List<String> args) async {
  final (mode, project, sdk) = (args[0], args[1], args[2]);
  final request = mode == 'edit'
      ? jsonDecode(File('$project/.wally-operation.json').readAsStringSync())
            as Map<String, dynamic>
      : null;
  final published = request == null
      ? null
      : jsonDecode(File('$project/.wally-published.json').readAsStringSync())
            as Map<String, dynamic>;
  final requestedPaths = request == null
      ? null
      : {
          for (final key in ['widget', 'target'])
            if (published![request[key]]?['path'] case final String path) path,
        };
  final cache = Platform.environment['WALLY_ANALYZER_CACHE'];
  final contexts = AnalysisContextCollectionImpl(
    includedPaths: ['$project/lib'],
    sdkPath: '$sdk/bin/cache/dart-sdk',
    byteStore: cache == null ? null : FileByteStore(cache),
  );
  try {
    final sites = <String, Site>{};
    final sources = <String, String>{};
    final files =
        Directory('$project/lib')
            .listSync(recursive: true)
            .whereType<File>()
            .where((file) => file.path.endsWith('.dart'))
            .toList()
          ..sort((a, b) => a.path.compareTo(b.path));
    for (final file in files) {
      final path = file.path.substring(project.length + 1);
      if (requestedPaths != null && !requestedPaths.contains(path)) continue;
      // Parts cannot receive their own import. Leave their widget sites read-only.
      if (path == 'lib/wally_visual_probe.dart') continue;
      final result = await contexts
          .contextFor(file.path)
          .currentSession
          .getResolvedUnit(file.path);
      if (result is! ResolvedUnitResult ||
          result.unit.directives.any((node) => node is PartOfDirective))
        continue;
      sources[path] = result.content;
      result.unit.accept(WidgetSites(project, path, result, sites));
    }
    if (mode == 'instrument' || mode == 'map') {
      final staged = Directory('$project/.wally-visual')..createSync();
      final mapped = sites.values
          .where((site) => site.probe)
          .take(1500)
          .toList();
      final paths = mode == 'instrument'
          ? mapped.map((site) => site.path).toSet()
          : <String>{};
      final probe = paths.isEmpty ? null : probeImport(project);
      for (final path in paths) {
        final edits = <Patch>[];
        for (final site in mapped.where((site) => site.path == path)) {
          final node = site.node;
          // A const probe inherits the enclosing constant context. Its child
          // keeps the original key, constructor, arguments and constant context.
          final explicit = node.keyword?.lexeme == 'const' ? 'const ' : '';
          final empty =
              site.children?.elements.isEmpty == true || site.slot != null;
          edits.add((
            node.offset,
            node.offset,
            "${explicit}_wallyVisual.Probe('${site.id}', empty: $empty, child: ",
          ));
          edits.add((node.end, node.end, ')'));
        }
        final destination = File('${staged.path}/$path');
        destination.parent.createSync(recursive: true);
        // Place the import after a library directive (or a script tag).
        final unit = mapped.firstWhere((site) => site.path == path).result.unit;
        final libraryDirective = unit.directives
            .whereType<LibraryDirective>()
            .firstOrNull;
        final insertion =
            libraryDirective?.end ??
            unit.directives.firstOrNull?.offset ??
            unit.declarations.firstOrNull?.offset ??
            unit.scriptTag?.end ??
            0;
        edits.add((
          insertion,
          insertion,
          "\nimport '$probe' as _wallyVisual;\n",
        ));
        destination.writeAsStringSync(patch(sources[path]!, edits));
      }
      File('${staged.path}/widgets.json').writeAsStringSync(
        jsonEncode({for (final site in mapped) site.id: site.describe(sites)}),
      );
    } else {
      try {
        final (path, revised) = apply(request!, sites, published!);
        File(
          '$project/.wally-result.json',
        ).writeAsStringSync(jsonEncode({'path': path, 'source': revised}));
      } on EditError catch (error) {
        File(
          '$project/.wally-result.json',
        ).writeAsStringSync(jsonEncode({'error': error.message}));
      }
    }
  } finally {
    await contexts.dispose();
  }
}

typedef Patch = (int, int, String);

String patch(String source, List<Patch> edits) {
  edits.sort((a, b) => b.$1.compareTo(a.$1));
  for (final (start, end, replacement) in edits) {
    source = source.replaceRange(start, end, replacement);
  }
  return source;
}

class EditError implements Exception {
  EditError(this.message);
  final String message;
}

Never reject(String message) => throw EditError(message);

String digest(String text) => sha256.convert(utf8.encode(text)).toString();

String probeImport(String project) {
  final config = File('$project/.dart_tool/package_config.json');
  final packages = jsonDecode(config.readAsStringSync())['packages'] as List;
  final root = Directory(project).uri;
  final package = packages.firstWhere(
    (entry) => config.uri.resolve(entry['rootUri']) == root,
  );
  return "package:${package['name']}/wally_visual_probe.dart";
}

class WidgetSites extends RecursiveAstVisitor<void> {
  WidgetSites(this.project, this.path, this.result, this.sites);
  final String project, path;
  final ResolvedUnitResult result;
  final Map<String, Site> sites;
  late final checksum = digest(result.content);

  @override
  void visitInstanceCreationExpression(InstanceCreationExpression node) {
    final ctor = node.constructorName;
    final element = ctor.element?.enclosingElement;
    final type = element?.name;
    final uri = element?.library.uri.toString() ?? '';
    final localWidget =
        element is ClassElement &&
        element.library.firstFragment.source.fullName.startsWith(
          '$project/lib/',
        ) &&
        element.allSupertypes.any(isWidget) &&
        !element.allSupertypes.any(
          (type) => type.element.name == 'ParentDataWidget',
        );
    if (type != null &&
        (localWidget ||
            (supported.contains(type) &&
                uri.startsWith('package:flutter/src/')) ||
            (type == 'SvgPicture' && uri.startsWith('package:flutter_svg/')))) {
      final route = <String>[];
      AstNode current = node;
      for (
        var parent = current.parent;
        parent != null;
        parent = parent.parent
      ) {
        if (parent is NamedCompilationUnitMember) {
          route.add(parent.name.lexeme);
          break;
        }
        route.add(switch (parent) {
          MethodDeclaration() => parent.name.lexeme,
          NamedExpression() => parent.name.label.name,
          _ => directChildren(parent).indexOf(current).toString(),
        });
        current = parent;
      }
      final id = digest(
        '$path:$type:${route.reversed.join('.')}',
      ).substring(0, 24);
      sites[id] = Site(id, path, type, node, result, checksum, localWidget);
    }
    super.visitInstanceCreationExpression(node);
  }
}

class Site {
  Site(
    this.id,
    this.path,
    this.type,
    this.node,
    this.result,
    this.checksum,
    this.localWidget,
  );
  final bool localWidget;
  final String id, path, type, checksum;
  final InstanceCreationExpression node;
  final ResolvedUnitResult result;

  String get source => result.content;

  Expression? arg(String name) => named(node.argumentList, name)?.expression;

  ListLiteral? get children {
    final value = arg('children');
    if (!multi.contains(type) || node.constructorName.name != null) return null;
    if (value is ListLiteral &&
        value.elements.every((entry) => entry is Expression))
      return value;
    return null;
  }

  String? get slot {
    final name = single[type];
    if (name == null || node.constructorName.name != null) return null;
    final value = arg(name);
    return value == null || value is NullLiteral ? name : null;
  }

  AstNode? get owner {
    final parent = node.parent;
    final namedChild = parent is ListLiteral ? parent.parent : parent;
    return namedChild is NamedExpression ? namedChild.parent?.parent : null;
  }

  // Moving an explicit key under an unkeyed probe would change how Flutter
  // reconciles the widget when the app itself updates its layout.
  bool get probe =>
      arg('key') == null && !parentData.contains(type) && widgetContext(node);

  // Only constructor sites in a normal widget-building method are writable.
  // A repeating builder or loop can produce many runtime widgets at one site.
  bool get editable {
    for (var parent = node.parent; parent != null; parent = parent.parent) {
      if ((parent is FunctionExpression && !isStatefulBuilder(parent)) ||
          parent is ForElement ||
          parent is ForStatement ||
          parent is WhileStatement ||
          parent is DoStatement ||
          parent is SpreadElement)
        return false;
      if (parent is MethodDeclaration) return parent.name.lexeme == 'build';
    }
    return false;
  }

  // Moving expressions across lexical blocks or patterns can rebind identifiers.
  List<AstNode> get scope {
    final scopes = <AstNode>[];
    AstNode child = node;
    for (var parent = node.parent; parent != null; parent = parent.parent) {
      if (parent is IfElement) {
        // A collection if-case can introduce variables in one branch only.
        scopes.add(child);
      } else if (parent is Block ||
          parent is FunctionBody ||
          parent is IfStatement ||
          parent is SwitchMember ||
          parent is SwitchExpressionCase ||
          parent is ConditionalExpression ||
          parent is VariableDeclaration)
        scopes.add(parent);
      child = parent;
    }
    return scopes;
  }

  bool get material => result.unit.directives.whereType<ImportDirective>().any(
    (entry) =>
        entry.uri.stringValue == 'package:flutter/material.dart' &&
        entry.prefix == null &&
        entry.combinators.isEmpty,
  );

  bool get constantLayout => node.isConst || children?.constKeyword != null;

  String get axis {
    if (type == 'Stack') return 'stack';
    if (type == 'Row' ||
        arg('direction')?.toSource() == 'Axis.horizontal' ||
        arg('scrollDirection')?.toSource() == 'Axis.horizontal')
      return 'horizontal';
    return 'vertical';
  }

  Map<String, Object?> describe(Map<String, Site> sites) {
    final containing = sites.values
        .where((site) => site.node == owner)
        .firstOrNull;
    final list = containing?.children;
    final position = list?.elements.indexOf(node) ?? -1;
    final singleChild =
        containing != null &&
        single[containing.type] != null &&
        containing.arg(single[containing.type]!) == node;
    final location = result.lineInfo.getLocation(node.offset);
    AstNode? declaration = node.parent;
    while (declaration != null && declaration is! NamedCompilationUnitMember) {
      declaration = declaration.parent;
    }
    final enclosing = node.thisOrAncestorOfType<ClassDeclaration>();
    final superclass = enclosing?.extendsClause?.superclass;
    final stateFor = superclass?.name.lexeme == 'State'
        ? superclass?.typeArguments?.arguments.firstOrNull
        : null;
    final componentName =
        stateFor?.toSource() ??
        (declaration is NamedCompilationUnitMember
            ? declaration.name.lexeme
            : null);
    return {
      'mappingVersion': 4,
      'type': type,
      'component': componentName,
      'custom': localWidget,
      'repeating': !editable,
      'path': path,
      'line': location.lineNumber,
      'column': location.columnNumber,
      'start': node.offset,
      'end': node.end,
      'checksum': checksum,
      'editable': editable,
      'properties': editable
          ? propertiesFor(this).values.map((entry) => entry.describe()).toList()
          : [],
      'layout': editable && children != null ? axis : null,
      'emptySlot': editable && slot != null,
      'insert': material,
      'constant': constantLayout,
      'acceptsImage':
          editable &&
          !node.inConstantContext &&
          {'Image', 'SvgPicture', 'Icon'}.contains(type),
      'acceptsFont':
          editable &&
          type == 'Text' &&
          material &&
          (!(node.isConst || node.inConstantContext) ||
              arg('style') == null ||
              arg('style') is InstanceCreationExpression),
      'canBeConst': canBeConst(node),
      'scope': scope.map((node) => node.offset).join('.'),
      'parent': containing?.id,
      'position': position,
      'count': children?.elements.length,
      'move':
          editable &&
          containing?.editable == true &&
          (position >= 0 || singleChild),
      'delete':
          editable &&
          containing?.editable == true &&
          (position >= 0 || singleChild),
      'duplicate':
          editable &&
          containing?.editable == true &&
          position >= 0 &&
          !hasKey(node),
    };
  }
}

bool isStatefulBuilder(FunctionExpression closure) {
  final argument = closure.parent;
  if (argument is! NamedExpression || argument.name.label.name != 'builder')
    return false;
  final widget = argument.parent?.parent;
  if (widget is! InstanceCreationExpression) return false;
  final type = widget.constructorName.element?.enclosingElement;
  return type?.name == 'StatefulBuilder' &&
      type?.library.uri.toString() == 'package:flutter/src/widgets/basic.dart';
}

DartType? parameterType(Expression node) {
  final parent = node.parent;
  return (parent is NamedExpression ? parent : node)
      .correspondingParameter
      ?.type;
}

bool isWidget(DartType? type) =>
    type is InterfaceType &&
    type.element.name == 'Widget' &&
    type.element.library.uri.toString() ==
        'package:flutter/src/widgets/framework.dart';

bool widgetList(AstNode? node) {
  if (node is ListLiteral) {
    final type = parameterType(node);
    return type is InterfaceType &&
        type.isDartCoreList &&
        isWidget(type.typeArguments.single);
  }
  if (node is IfElement || node is ForElement) return widgetList(node?.parent);
  return false;
}

bool widgetContext(Expression node) {
  final parent = node.parent;
  if (parent is ArgumentList || parent is NamedExpression)
    return isWidget(parameterType(node));
  if (parent is ListLiteral || parent is IfElement || parent is ForElement) {
    return widgetList(parent);
  }
  if (parent is ConditionalExpression || parent is ParenthesizedExpression) {
    return widgetContext(parent as Expression);
  }
  if (parent is ReturnStatement || parent is ExpressionFunctionBody) {
    final closure = node.thisOrAncestorOfType<FunctionExpression>();
    if (closure != null) {
      final type = parameterType(closure);
      return type is FunctionType && isWidget(type.returnType);
    }
    return node
            .thisOrAncestorOfType<MethodDeclaration>()
            ?.returnType
            ?.toSource() ==
        'Widget';
  }
  return false;
}

NamedExpression? named(ArgumentList arguments, String key) => arguments
    .arguments
    .whereType<NamedExpression>()
    .where((arg) => arg.name.label.name == key)
    .firstOrNull;

// In unclear cases defer to Code instead of moving runtime expressions into a
// constant list. Dart still validates the rewritten program before publishing.
bool canBeConst(AstNode node) => switch (node) {
  InstanceCreationExpression() =>
    node.isConst ||
        (node.constructorName.element?.isConst == true &&
            node.argumentList.arguments.every(canBeConst)),
  NamedExpression() => canBeConst(node.expression),
  ListLiteral() => node.elements.every(canBeConst),
  ParenthesizedExpression() => canBeConst(node.expression),
  StringLiteral() => node is SimpleStringLiteral,
  IntegerLiteral() ||
  DoubleLiteral() ||
  BooleanLiteral() ||
  NullLiteral() => true,
  _ => false,
};

bool hasKey(AstNode node) {
  if (node is NamedExpression && node.name.label.name == 'key') return true;
  return directChildren(node).any(hasKey);
}

(String, String) apply(
  Map<String, dynamic> request,
  Map<String, Site> sites,
  Map<String, dynamic> published,
) {
  Site select(String key) {
    final id = request[key];
    final site = sites[id];
    if (site == null ||
        !site.probe ||
        !site.editable ||
        published[id]?['checksum'] != site.checksum) {
      reject('This widget has no editable source in the current preview.');
    }
    return site;
  }

  final operation = request['operation'];
  final site = select(operation == 'insert' ? 'target' : 'widget');
  final edits = <Patch>[];
  if (operation == 'asset') {
    edits.addAll(assetEdits(site, request));
  } else if (operation == 'property' || operation == 'resize') {
    final properties = propertiesFor(site);
    if (operation == 'property') {
      final property =
          properties[request['property']] ??
          reject('This property uses a dynamic value.');
      edits.addAll(property.change(request['value']));
    } else {
      final width =
          properties['width'] ?? reject('This widget cannot be resized.');
      final height =
          properties['height'] ?? reject('This widget cannot be resized.');
      edits.addAll(
        mergeArguments([
          ...width.change(request['width']),
          ...height.change(request['height']),
        ]),
      );
    }
  } else if (operation == 'insert') {
    if (!site.material)
      reject(
        'This file needs an unprefixed Flutter Material import to insert components.',
      );
    final component =
        library[request['component']] ??
        reject('Choose a component from the library.');
    if (site.constantLayout &&
        nonConstantComponents.contains(request['component'])) {
      reject('This component requires a non-constant layout.');
    }
    edits.add(insert(site, request['index'], component));
  } else {
    final owner = sites.values
        .where((entry) => entry.node == site.owner && entry.editable)
        .firstOrNull;
    final list = owner?.children;
    final index = list?.elements.indexOf(site.node) ?? -1;
    final slot =
        owner != null && owner.arg(single[owner.type] ?? '') == site.node;
    if (owner == null || (index < 0 && !slot)) {
      reject('This widget is not a direct editable layout child.');
    }
    final removal = slot
        ? [(site.node.offset, site.node.end, 'null')]
        : remove(site.node);
    if (operation == 'delete') {
      edits.addAll(removal);
    } else if (operation == 'duplicate') {
      if (index < 0 || hasKey(site.node))
        reject('This widget cannot be duplicated safely.');
      edits.add(insert(owner, index + 1, slice(site)));
    } else if (operation == 'move') {
      final target = select('target');
      if (target.path != site.path ||
          !sameScope(site, target) ||
          (target.node.offset >= site.node.offset &&
              target.node.end <= site.node.end)) {
        reject(
          'Move components within the same source scope and outside their own children.',
        );
      }
      if (target == owner &&
          (request['index'] == index || request['index'] == index + 1)) {
        reject('The widget is already in that position.');
      }
      if (target.constantLayout && !canBeConst(site.node)) {
        reject('This widget requires a non-constant layout.');
      }
      final prefix = site.node.isConst && site.node.keyword == null
          ? 'const '
          : '';
      edits.addAll(removal);
      edits.add(insert(target, request['index'], '$prefix${slice(site)}'));
    } else {
      reject('Unknown visual change.');
    }
  }
  return (site.path, patch(site.source, edits));
}

String slice(Site site) =>
    site.source.substring(site.node.offset, site.node.end);

bool sameScope(Site a, Site b) =>
    a.scope.length == b.scope.length &&
    a.scope.indexed.every((entry) => identical(entry.$2, b.scope[entry.$1]));

List<Patch> assetEdits(Site site, Map<String, dynamic> request) {
  final asset = request['asset'] as Map<String, dynamic>;
  final path = asset['path'] as String;
  if (!RegExp(r'^assets/wally/[a-f0-9-]{36}\.[a-z]+$').hasMatch(path)) {
    reject('This asset has no usable Flutter path.');
  }
  final family = asset['family'] as String?;
  if (family != null) {
    if (site.type != 'Text' ||
        !site.material ||
        !RegExp(r'^WallyFont_[a-f0-9]{32}$').hasMatch(family)) {
      reject('Choose a Text widget with a Material import to apply this font.');
    }
    final style = site.arg('style');
    if (style == null) {
      return [
        addArgument(
          site.node.argumentList,
          "style: const TextStyle(fontFamily: '$family')",
        ),
      ];
    }
    if (style is InstanceCreationExpression &&
        style.constructorName.element?.enclosingElement.name == 'TextStyle') {
      final familyArgument = named(
        style.argumentList,
        'fontFamily',
      )?.expression;
      return [
        familyArgument == null
            ? addArgument(style.argumentList, "fontFamily: '$family'")
            : (familyArgument.offset, familyArgument.end, "'$family'"),
      ];
    }
    if (site.node.isConst || site.node.inConstantContext) {
      reject(
        'This constant Text widget uses a shared style. Edit the style in Dart or with AI.',
      );
    }
    return [
      (
        style.offset,
        style.end,
        "(${style.toSource()} ?? const TextStyle()).copyWith(fontFamily: '$family')",
      ),
    ];
  }
  if (!{'Image', 'SvgPicture', 'Icon'}.contains(site.type) ||
      site.node.inConstantContext) {
    reject('Choose an image or icon outside of a constant layout.');
  }
  final svg = asset['extension'] == 'svg';
  final sameKind = svg ? site.type == 'SvgPicture' : site.type == 'Image';
  final name = site.node.constructorName.type.toSource();
  final common = {
    'key',
    'width',
    'height',
    'fit',
    'alignment',
    'semanticsLabel',
  };
  final imageOptions = {
    'repeat',
    'centerSlice',
    'matchTextDirection',
    'gaplessPlayback',
    'filterQuality',
    'opacity',
    'color',
    'colorBlendMode',
    'excludeFromSemantics',
    'frameBuilder',
    'errorBuilder',
    'isAntiAlias',
  };
  final args = <String>[];
  for (final argument
      in site.node.argumentList.arguments.whereType<NamedExpression>()) {
    final label = argument.name.label.name;
    if (common.contains(label) ||
        (sameKind &&
            (svg
                ? !{
                    'headers',
                    'httpClient',
                    'package',
                    'bundle',
                  }.contains(label)
                : imageOptions.contains(label)))) {
      args.add(argument.toSource());
    }
  }
  final size = site.type == 'Icon' ? site.arg('size') : null;
  if (size != null)
    args.addAll(['width: ${size.toSource()}', 'height: ${size.toSource()}']);
  final edits = <Patch>[];
  var widget = sameKind ? name : 'Image';
  if (!svg && !sameKind && !site.material) {
    reject(
      'This file needs an unprefixed Flutter Material import to insert an image.',
    );
  }
  if (svg && !sameKind) {
    const uri = 'package:flutter_svg/flutter_svg.dart';
    final imports = site.result.unit.directives.whereType<ImportDirective>();
    final existing = imports
        .where(
          (directive) =>
              directive.uri.stringValue == uri && directive.combinators.isEmpty,
        )
        .firstOrNull;
    if (existing != null) {
      final prefix = existing.prefix?.name;
      widget = prefix == null ? 'SvgPicture' : '$prefix.SvgPicture';
    } else {
      var prefix = 'wallySvg';
      while (site.source.contains(prefix)) {
        prefix += '_';
      }
      widget = '$prefix.SvgPicture';
      final library = site.result.unit.directives
          .whereType<LibraryDirective>()
          .firstOrNull;
      final offset =
          imports.firstOrNull?.offset ??
          library?.end ??
          site.result.unit.scriptTag?.end ??
          0;
      edits.add((offset, offset, "\nimport '$uri' as $prefix;\n"));
    }
  }
  final arguments = ["'$path'", ...args].join(', ');
  edits.add((site.node.offset, site.node.end, '$widget.asset($arguments)'));
  return edits;
}

List<Patch> remove(Expression node) {
  final comma = node.endToken.next;
  if (comma?.lexeme == ',') {
    return [(node.offset, node.end, ''), (comma!.offset, comma.end, '')];
  }
  final previous = node.beginToken.previous;
  return [
    (node.offset, node.end, ''),
    if (previous?.lexeme == ',') (previous!.offset, previous.end, ''),
  ];
}

Patch insert(Site target, Object? index, String code) {
  final list = target.children;
  if (list == null) {
    final name =
        target.slot ?? reject('This container has no available child slot.');
    if (index != 0) reject('Invalid drop position.');
    final existing = target.arg(name);
    return existing == null
        ? addArgument(target.node.argumentList, '$name: $code')
        : (existing.offset, existing.end, code);
  }
  final elements = list.elements;
  if (index is! int || index < 0 || index > elements.length)
    reject('Invalid drop position.');
  if (index < elements.length) {
    final offset = elements[index].offset;
    return (offset, offset, '$code, ');
  }
  final offset = list.rightBracket.offset;
  final comma =
      elements.isNotEmpty && elements.last.endToken.next?.lexeme != ','
      ? ', '
      : '';
  return (offset, offset, '$comma$code,');
}

List<AstNode> directChildren(AstNode node) {
  final visitor = _DirectChildren();
  node.visitChildren(visitor);
  return visitor.nodes;
}

class _DirectChildren extends GeneralizingAstVisitor<void> {
  final nodes = <AstNode>[];

  @override
  void visitNode(AstNode node) => nodes.add(node);
}
