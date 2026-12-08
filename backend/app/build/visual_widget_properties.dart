import 'dart:convert';

import 'package:analyzer/dart/ast/ast.dart';

import 'visual_widgets.dart' show EditError, Site, Patch, named, reject;

typedef ReadValue = String? Function(Expression);
typedef WriteValue = String Function(String);

class Property {
  Property(
    this.id,
    this.label,
    this.value,
    this.encode,
    this.replace,
    this.options,
  );

  final String id, label, value;
  final WriteValue encode;
  final List<Patch> Function(String) replace;
  final List<String> options;

  List<Patch> change(Object? updated) {
    if (updated is! String) reject('Enter a valid value for $label.');
    if (updated == value) return [];
    final next = encode(updated);
    if (value.isNotEmpty) {
      try {
        if (next == encode(value)) return [];
      } on EditError {
        // Older source can contain values that this editor no longer accepts.
      }
    }
    return replace(next);
  }

  Map<String, Object> describe() => {
    'id': id,
    'label': label,
    'value': value,
    if (options.isNotEmpty) 'options': options,
  };
}

Map<String, Property> propertiesFor(Site site) {
  final properties = <String, Property>{};
  final args = site.node.argumentList;
  final type = site.type;

  void field(
    String id,
    String label,
    ReadValue read,
    WriteValue write, {
    String? argument,
    ArgumentList? list,
    List<Patch> Function(String)? create,
    List<String> options = const [],
    String fallback = '',
  }) {
    final key = argument ?? id;
    final parent = list ?? args;
    final expr = create != null && list == null
        ? null
        : named(parent, key)?.expression;
    final value = expr == null || expr is NullLiteral ? fallback : read(expr);
    if (value == null) return;
    properties[id] = Property(
      id,
      label,
      value,
      write,
      (code) => [
        if (expr != null)
          (expr.offset, expr.end, code)
        else if (create == null || list != null)
          addArgument(parent, '$key: $code'),
        if (expr == null && create != null && list == null)
          ...create('$key: $code'),
      ],
      options,
    );
  }

  void nested(
    String name,
    String path,
    String constructor,
    void Function(ArgumentList?, List<Patch> Function(String)) fields,
  ) {
    final expression = site.arg(name);
    if (expression != null &&
        expression is! NullLiteral &&
        constructorArgs(expression, path) == null)
      return;
    fields(
      constructorArgs(expression, path),
      (argument) => [
        if (expression == null)
          addArgument(args, '$name: $constructor($argument)')
        else
          (expression.offset, expression.end, '$constructor($argument)'),
      ],
    );
  }

  void positional(String id, String label, ReadValue read, WriteValue encode) {
    final first = args.arguments.firstOrNull;
    final value = first == null || first is NamedExpression
        ? null
        : read(first);
    if (first != null && value != null) {
      properties[id] = Property(
        id,
        label,
        value,
        encode,
        (code) => [(first.offset, first.end, code)],
        const [],
      );
    }
  }

  if (type == 'Text' && site.node.constructorName.name == null) {
    positional('text', 'Text', readString, dartString);
  }
  if (type == 'Icon') positional('icon', 'Material icon', iconRead, iconWrite);

  // Adding framework constructors or constants requires their names in scope.
  if (site.material) {
    if (type == 'Text') {
      nested('style', 'TextStyle', 'const TextStyle', (list, create) {
        field(
          'fontSize',
          'Font size',
          readNumber,
          positive,
          list: list,
          create: create,
        );
        field(
          'fontWeight',
          'Font weight',
          weightRead,
          weightWrite,
          list: list,
          create: create,
          options: weights,
        );
        field(
          'textColor',
          'Text color',
          colorRead,
          colorWrite,
          argument: 'color',
          list: list,
          create: create,
        );
      });
      field(
        'textAlign',
        'Text alignment',
        (value) => enumRead(value, 'TextAlign', textAligns),
        (value) => enumWrite(value, 'TextAlign', textAligns),
        options: textAligns,
      );
    }
    if ({
      'ElevatedButton',
      'TextButton',
      'OutlinedButton',
      'FilledButton',
    }.contains(type)) {
      final style = site.arg('style');
      if (style is MethodInvocation &&
          style.methodName.name == 'styleFrom' &&
          _frameworkType(style.methodName.element?.library?.uri)) {
        field(
          'background',
          'Background color',
          colorRead,
          colorWrite,
          argument: 'backgroundColor',
          list: style.argumentList,
        );
        field(
          'foreground',
          'Foreground color',
          colorRead,
          colorWrite,
          argument: 'foregroundColor',
          list: style.argumentList,
        );
        field(
          'padding',
          'Padding (all or L, T, R, B)',
          insetsRead,
          insetsWrite,
          list: style.argumentList,
        );
      } else {
        nested('style', 'ButtonStyle', 'const ButtonStyle', (list, create) {
          String? readState(Expression value, ReadValue read) {
            final state = constructorArgs(value, 'WidgetStatePropertyAll');
            final argument = state?.arguments.firstOrNull;
            return argument == null ? null : read(argument);
          }

          String writeState(String value, WriteValue write) =>
              'const WidgetStatePropertyAll(${write(value)})';
          for (final (id, label, argument) in [
            ('background', 'Background color', 'backgroundColor'),
            ('foreground', 'Foreground color', 'foregroundColor'),
          ]) {
            field(
              id,
              label,
              (value) => readState(value, colorRead),
              (value) => writeState(value, colorWrite),
              argument: argument,
              list: list,
              create: create,
            );
          }
          field(
            'padding',
            'Padding (all or L, T, R, B)',
            (value) => readState(value, insetsRead),
            (value) => writeState(value, insetsWrite),
            list: list,
            create: create,
          );
        });
      }
    }
    if (type == 'TextField') {
      nested('decoration', 'InputDecoration', 'const InputDecoration', (
        list,
        create,
      ) {
        field(
          'labelText',
          'Label',
          readString,
          dartString,
          list: list,
          create: create,
        );
        field(
          'hintText',
          'Placeholder',
          readString,
          dartString,
          list: list,
          create: create,
        );
        final filled = list == null ? null : named(list, 'filled')?.expression;
        if (filled?.toSource() == 'true') {
          field(
            'fillColor',
            'Background color',
            colorRead,
            colorWrite,
            list: list,
            create: create,
          );
        }
      });
    }
    if ({'Container', 'Padding'}.contains(type)) {
      field('padding', 'Padding (all or L, T, R, B)', insetsRead, insetsWrite);
    }
    if ({'Container', 'Card'}.contains(type)) {
      field('margin', 'Margin (all or L, T, R, B)', insetsRead, insetsWrite);
    }
    if (type == 'Container' || type == 'DecoratedBox') {
      final decoration = site.arg('decoration');
      final color = site.arg('color');
      final useColor = color != null && color is! NullLiteral;
      void boxFields(ArgumentList? list, List<Patch> Function(String) create) {
        if (!useColor) {
          field(
            'background',
            'Background color',
            colorRead,
            colorWrite,
            argument: 'color',
            list: list,
            create: create,
          );
        }
        field(
          'radius',
          'Border radius',
          radiusRead,
          (value) => 'BorderRadius.all(Radius.circular(${positive(value)}))',
          argument: 'borderRadius',
          list: list,
          create: create,
        );
        field(
          'border',
          'Border color',
          borderRead,
          (value) {
            final border = list == null
                ? null
                : named(list, 'border')?.expression;
            final width = constructorArgs(border, 'Border.all');
            return 'Border.all(color: ${colorWrite(value)}${preserve(width, 'width')})';
          },
          list: list,
          create: create,
        );
        field(
          'borderWidth',
          'Border width',
          borderWidthRead,
          (value) {
            final border = list == null
                ? null
                : named(list, 'border')?.expression;
            final color = constructorArgs(border, 'Border.all');
            return 'Border.all(width: ${positive(value)}${preserve(color, 'color')})';
          },
          argument: 'border',
          list: list,
          create: create,
        );
        final shadow = list == null
            ? null
            : named(list, 'boxShadow')?.expression;
        final shadowArgs = shadow is ListLiteral && shadow.elements.length == 1
            ? constructorArgs(shadow.elements.single, 'BoxShadow')
            : null;
        if (shadow == null || shadow is NullLiteral || shadowArgs != null) {
          if (shadowArgs != null) {
            field(
              'shadow',
              'Shadow blur',
              readNumber,
              positive,
              argument: 'blurRadius',
              list: shadowArgs,
            );
          } else {
            field(
              'shadow',
              'Shadow blur',
              (_) => '',
              (value) =>
                  '[BoxShadow(blurRadius: ${positive(value)}, color: const Color(0x33000000))]',
              argument: 'boxShadow',
              list: list,
              create: create,
            );
          }
        }
      }

      if (useColor) {
        field(
          'background',
          'Background color',
          colorRead,
          colorWrite,
          argument: 'color',
        );
        final colorArg = named(args, 'color')!;
        final originalColor = site.source.substring(color!.offset, color.end);
        boxFields(null, (argument) {
          final styled = 'BoxDecoration(color: $originalColor, $argument)';
          return [
            if (decoration == null)
              (colorArg.offset, colorArg.end, 'decoration: $styled')
            else ...[
              (color.offset, color.end, 'null'),
              (decoration.offset, decoration.end, styled),
            ],
          ];
        });
      } else {
        nested('decoration', 'BoxDecoration', 'BoxDecoration', boxFields);
      }
    }
    if ({'Card', 'Divider', 'Icon'}.contains(type)) {
      field(
        'background',
        type == 'Icon' || type == 'Divider' ? 'Color' : 'Background color',
        colorRead,
        colorWrite,
        argument: 'color',
      );
    }
    if (type == 'Card') {
      field('elevation', 'Elevation', readNumber, positive);
      field(
        'radius',
        'Border radius',
        shapeRadiusRead,
        (value) =>
            'RoundedRectangleBorder(borderRadius: BorderRadius.all(Radius.circular(${positive(value)})))',
        argument: 'shape',
      );
    }
    if ({'Align', 'Container', 'Stack'}.contains(type)) {
      field(
        'alignment',
        'Alignment',
        (value) => enumRead(value, 'Alignment', alignments),
        (value) => enumWrite(value, 'Alignment', alignments),
        options: alignments,
      );
    }
    if ({'Row', 'Column', 'Flex'}.contains(type)) {
      field(
        'mainAxisAlignment',
        'Main axis alignment',
        (value) => enumRead(value, 'MainAxisAlignment', mainAxis),
        (value) => enumWrite(value, 'MainAxisAlignment', mainAxis),
        options: mainAxis,
      );
      field(
        'crossAxisAlignment',
        'Cross axis alignment',
        (value) => enumRead(value, 'CrossAxisAlignment', crossAxis),
        (value) => enumWrite(value, 'CrossAxisAlignment', crossAxis),
        options: crossAxis,
      );
    }
    if (type == 'Image' && site.node.constructorName.name == null) {
      final image = site.arg('image');
      final asset = constructorArgs(image, 'AssetImage');
      final network = constructorArgs(image, 'NetworkImage');
      if (asset != null || network != null) {
        final literal = (asset ?? network)!.arguments.firstOrNull;
        if (literal is SimpleStringLiteral) {
          final value = literal.value;
          properties['image'] = Property(
            'image',
            asset != null ? 'Image asset' : 'Image URL',
            value,
            asset != null ? dartString : imageUrl,
            (code) => [(literal.offset, literal.end, code)],
            const [],
          );
        }
      }
    }
  }
  if (type == 'Image' &&
      {'asset', 'network'}.contains(site.node.constructorName.name?.name)) {
    final network = site.node.constructorName.name?.name == 'network';
    positional(
      'image',
      network ? 'Image URL' : 'Image asset',
      readString,
      network ? imageUrl : dartString,
    );
  }
  if ({'Container', 'SizedBox', 'Image'}.contains(type) &&
      (type == 'Image' || site.node.constructorName.name == null)) {
    field('width', 'Width', readNumber, positive);
    field('height', 'Height', readNumber, positive);
  }
  if ({'Row', 'Column', 'Flex', 'Wrap'}.contains(type) &&
      site.node.constructorName.element?.formalParameters.any(
            (entry) => entry.name == 'spacing',
          ) ==
          true) {
    field('spacing', 'Spacing', readNumber, positive);
  }
  if (type == 'Wrap') field('runSpacing', 'Run spacing', readNumber, positive);
  if ({'Checkbox', 'Switch'}.contains(type)) {
    field(
      'value',
      'Checked',
      (value) => value is BooleanLiteral ? value.value.toString() : null,
      (value) => value == 'true' || value == 'false'
          ? value
          : reject('Choose true or false.'),
      options: const ['true', 'false'],
    );
  }
  if ({'ColoredBox', 'Material'}.contains(type) && site.material) {
    field(
      'background',
      'Background color',
      colorRead,
      colorWrite,
      argument: 'color',
    );
  }
  if (type == 'Icon') field('size', 'Icon size', readNumber, positive);
  if (type == 'Divider') {
    field('height', 'Height', readNumber, positive);
    field('thickness', 'Thickness', readNumber, positive);
  }
  return properties;
}

Patch addArgument(ArgumentList args, String code) {
  final offset = args.rightParenthesis.offset;
  final last = args.arguments.lastOrNull;
  final separator = last != null && last.endToken.next?.lexeme != ','
      ? ', '
      : '';
  return (offset, offset, '$separator$code,');
}

List<Patch> mergeArguments(List<Patch> edits) {
  if (edits.length != 2 || edits[0].$1 != edits[1].$1) return edits;
  final (offset, _, first) = edits[0];
  final second = edits[1].$3;
  return [
    (
      offset,
      offset,
      '$first ${second.startsWith(', ') ? second.substring(2) : second}',
    ),
  ];
}

String? readString(Expression expression) =>
    expression is SimpleStringLiteral ? expression.value : null;
String dartString(String value) => jsonEncode(value).replaceAll(r'$', r'\$');

String imageUrl(String value) {
  final uri = Uri.tryParse(value);
  if (uri == null ||
      uri.scheme != 'https' ||
      uri.host.isEmpty ||
      uri.userInfo.isNotEmpty) {
    reject('Enter an HTTPS image URL.');
  }
  return dartString(value);
}

String? readNumber(Expression expression) => switch (expression) {
  IntegerLiteral(:final value) => value?.toString(),
  DoubleLiteral(:final value) => value.toString(),
  _ => null,
};

String positive(String value) {
  final number = double.tryParse(value);
  if (number == null || !number.isFinite || number < 0 || number > 10000) {
    reject('Enter a number between 0 and 10000.');
  }
  return number.toString();
}

ArgumentList? constructorArgs(AstNode? value, String type) {
  if (value is InstanceCreationExpression &&
      value.constructorName.toSource() == type &&
      _frameworkType(value.constructorName.element?.library.uri)) {
    return value.argumentList;
  }
  return null;
}

bool _frameworkType(Uri? uri) =>
    uri.toString() == 'dart:ui' ||
    uri.toString().startsWith('package:flutter/src/');

String preserve(ArgumentList? list, String key) {
  final value = list == null ? null : named(list, key);
  return value == null ? '' : ', ${value.toSource()}';
}

String? colorRead(Expression value) {
  final args = constructorArgs(value, 'Color');
  final hex = args?.arguments.firstOrNull;
  final number = hex is IntegerLiteral ? hex.value : null;
  if (number != null) {
    return '#${number.toRadixString(16).padLeft(8, '0').toUpperCase()}';
  }
  final source = value.toSource();
  return materialColor.hasMatch(source) ? source : null;
}

final materialColor = RegExp(r'^Colors\.[a-zA-Z]+(?:\.shade[0-9]+)?$');

String colorWrite(String value) {
  if (materialColor.hasMatch(value)) return value;
  if (!RegExp(r'^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$').hasMatch(value)) {
    reject('Use #RRGGBB, #AARRGGBB, or a Flutter Colors value.');
  }
  return 'const Color(0x${value.length == 7 ? 'FF' : ''}${value.substring(1)})';
}

String? insetsRead(Expression value) {
  if (value.toSource() == 'EdgeInsets.zero') return '0';
  for (final type in ['all', 'fromLTRB', 'symmetric', 'only']) {
    final args = constructorArgs(value, 'EdgeInsets.$type');
    if (args == null) continue;
    if (type == 'all' || type == 'fromLTRB') {
      final values = args.arguments.map(readNumber).toList();
      return values.contains(null) ? null : values.join(', ');
    }
    String? read(String name) {
      final entry = named(args, name);
      return entry == null ? '0' : readNumber(entry.expression);
    }

    final values = type == 'symmetric'
        ? [
            read('horizontal'),
            read('vertical'),
            read('horizontal'),
            read('vertical'),
          ]
        : ['left', 'top', 'right', 'bottom'].map(read).toList();
    return values.contains(null) ? null : values.join(', ');
  }
  return null;
}

String insetsWrite(String input) {
  final values = input
      .split(',')
      .map((value) => positive(value.trim()))
      .toList();
  if (values.length == 1) return 'const EdgeInsets.all(${values.single})';
  if (values.length == 4)
    return 'const EdgeInsets.fromLTRB(${values.join(', ')})';
  reject('Enter one value or four values in left, top, right, bottom order.');
}

String? radiusRead(Expression value) {
  final own = constructorArgs(
    value,
    'BorderRadius.circular',
  )?.arguments.firstOrNull;
  final all = constructorArgs(value, 'BorderRadius.all')?.arguments.firstOrNull;
  final radius =
      own ?? constructorArgs(all, 'Radius.circular')?.arguments.firstOrNull;
  return radius == null ? null : readNumber(radius);
}

String? shapeRadiusRead(Expression value) {
  final args = constructorArgs(value, 'RoundedRectangleBorder');
  if (args == null || args.arguments.length != 1) return null;
  final radius = named(args, 'borderRadius')?.expression;
  return radius == null ? null : radiusRead(radius);
}

ArgumentList? simpleBorder(Expression value) {
  final args = constructorArgs(value, 'Border.all');
  return args?.arguments.every(
            (arg) =>
                arg is NamedExpression &&
                {'width', 'color'}.contains(arg.name.label.name),
          ) ==
          true
      ? args
      : null;
}

String? borderRead(Expression value) {
  final args = simpleBorder(value);
  if (args == null) return null;
  final color = named(args, 'color')?.expression;
  return color == null ? 'Colors.black' : colorRead(color);
}

String? borderWidthRead(Expression value) {
  final args = simpleBorder(value);
  if (args == null) return null;
  final width = named(args, 'width')?.expression;
  return width == null ? '1' : readNumber(width);
}

const alignments = [
  'topLeft',
  'topCenter',
  'topRight',
  'centerLeft',
  'center',
  'centerRight',
  'bottomLeft',
  'bottomCenter',
  'bottomRight',
];
const textAligns = ['start', 'center', 'end', 'left', 'right', 'justify'];
const mainAxis = [
  'start',
  'center',
  'end',
  'spaceBetween',
  'spaceAround',
  'spaceEvenly',
];
const crossAxis = ['start', 'center', 'end', 'stretch'];
const weights = [
  'w100',
  'w200',
  'w300',
  'w400',
  'w500',
  'w600',
  'w700',
  'w800',
  'w900',
  'normal',
  'bold',
];

String? enumRead(Expression value, String type, List<String> options) {
  final source = value.toSource();
  if (!source.startsWith('$type.')) return null;
  final member = source.substring(type.length + 1);
  return options.contains(member) ? member : null;
}

String enumWrite(String value, String type, List<String> options) {
  if (!options.contains(value)) reject('Choose a value from the list.');
  return '$type.$value';
}

String? weightRead(Expression value) => enumRead(value, 'FontWeight', weights);
String weightWrite(String value) => enumWrite(value, 'FontWeight', weights);

final iconName = RegExp(r'^[a-z][a-z0-9_]*$');
String? iconRead(Expression value) {
  final source = value.toSource();
  return source.startsWith('Icons.') && iconName.hasMatch(source.substring(6))
      ? source.substring(6)
      : null;
}

String iconWrite(String value) {
  if (!iconName.hasMatch(value)) reject('Enter a Flutter Material icon name.');
  return 'Icons.$value';
}
