"""Render registry presets as ordinary Flutter project source."""
import json

from app.generation.styles import STYLES, StyleId

THEME_PATH = "lib/wally_theme.dart"
DEFAULT_THEME = """theme: ThemeData(
        platform: TargetPlatform.android,
        primarySwatch: Colors.blue,
      ),"""
STYLE_THEME = "theme: WallyTheme.theme(),"


def render_theme(style_id: StyleId) -> str:
    style = STYLES[style_id]
    colors = style["colors"]
    typography = style["typography"]
    spacing = style["spacing"]
    shape = style["shape"]
    dark = style_id in {StyleId.LUXURY, StyleId.FUTURISTIC}

    def color(name: str) -> str:
        return f"Color(0xFF{colors[name][1:]})"

    return f"""import 'package:flutter/material.dart';

// App-wide defaults for the {style["name"]} preset.
abstract final class WallyTheme {{
  static const primary = {color("primary")};
  static const accent = {color("accent")};
  static const surface = {color("surface")};
  static const background = {color("background")};
  static const ink = {color("on_surface")};
  static const outline = {color("outline")};
  static const spacing = {spacing["unit"]}.0;
  static const pagePadding = {spacing["page"]}.0;
  static const radius = {shape["radius"]}.0;
  static const motion = Duration(milliseconds: {style["animation"]["duration_ms"]});

  static ThemeData theme() {{
    final scheme = ColorScheme.fromSeed(
      seedColor: primary,
      brightness: Brightness.{"dark" if dark else "light"},
    ).copyWith(
      primary: primary,
      onPrimary: const {color("on_primary")},
      secondary: accent,
      surface: surface,
      onSurface: ink,
      outline: outline,
    );
    final base = ThemeData(
      useMaterial3: true,
      platform: TargetPlatform.android,
      colorScheme: scheme,
      fontFamily: {json.dumps(typography["family"])},
      scaffoldBackgroundColor: background,
      visualDensity: VisualDensity.standard,
    );
    const title = TextStyle(fontWeight: FontWeight.w{typography["heading_weight"]},
      letterSpacing: {float(typography["tracking"])});
    const body = TextStyle(fontSize: {typography["body_size"]}.0);
    final corners = BorderRadius.circular(radius);
    const stroke = BorderSide(color: outline, width: {shape["border"]}.0);
    final outlined = RoundedRectangleBorder(borderRadius: corners, side: stroke);
    final rounded = RoundedRectangleBorder(borderRadius: corners);
    final fieldBorder = OutlineInputBorder(borderRadius: corners, borderSide: stroke);
    return base.copyWith(
      textTheme: base.textTheme.copyWith(
        displayLarge: base.textTheme.displayLarge?.merge(title),
        headlineMedium: base.textTheme.headlineMedium?.merge(title),
        titleLarge: base.textTheme.titleLarge?.merge(title),
        bodyLarge: base.textTheme.bodyLarge?.merge(body),
        bodyMedium: base.textTheme.bodyMedium?.merge(body),
      ),
      appBarTheme: const AppBarTheme(
        centerTitle: false,
        elevation: 0,
        backgroundColor: background,
        foregroundColor: ink,
        surfaceTintColor: Colors.transparent,
      ),
      cardTheme: base.cardTheme.copyWith(
        color: surface, elevation: {style["elevation"]}.0,
        shape: outlined, margin: const EdgeInsets.all(spacing / 2),
      ),
      filledButtonTheme: FilledButtonThemeData(
        style: FilledButton.styleFrom(
          shape: rounded,
          padding: const EdgeInsets.symmetric(horizontal: spacing * 2, vertical: spacing * 1.5),
        ),
      ),
      outlinedButtonTheme: OutlinedButtonThemeData(
        style: OutlinedButton.styleFrom(shape: rounded, side: stroke),
      ),
      inputDecorationTheme: InputDecorationTheme(
        filled: true,
        fillColor: surface,
        border: fieldBorder,
        enabledBorder: fieldBorder,
        contentPadding: const EdgeInsets.all(spacing * 1.5),
      ),
      chipTheme: base.chipTheme.copyWith(shape: rounded, side: stroke),
      dividerTheme: const DividerThemeData(color: outline, thickness: {shape["border"]}.0),
      navigationBarTheme: NavigationBarThemeData(
        backgroundColor: surface,
        indicatorShape: rounded,
        elevation: {style["elevation"]}.0,
      ),
    );
  }}
}}
"""


def attach_default_theme(source: str) -> str:
    """Wire the stock entry point. Custom entry points are edited by the project planner."""
    import_line = "import 'generated_app.dart';"
    if (source.count(DEFAULT_THEME) != 1 or source.count(import_line) != 1
            or "home: const GeneratedWidget()," not in source or "wally_theme.dart" in source):
        return source
    return source.replace(import_line, f"{import_line}\nimport 'wally_theme.dart';", 1).replace(
        DEFAULT_THEME, STYLE_THEME, 1,
    )


def has_style_theme(files: dict[str, str]) -> bool:
    return THEME_PATH in files and any(
        "WallyTheme.theme(" in content for path, content in files.items()
        if path.endswith(".dart") and path != THEME_PATH
    )
