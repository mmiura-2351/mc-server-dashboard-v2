package mc

import (
	"strings"
	"unicode"
)

// TextComponent is the part of a Minecraft JSON text component that the legacy
// § formatting codes can express (RELAY.md Section 7). Only the properties set
// are written, and extra is left out when empty: Minecraft's text-component
// codec refuses an empty extra list.
type TextComponent struct {
	Text          string          `json:"text"`
	Color         string          `json:"color,omitempty"`
	Bold          bool            `json:"bold,omitempty"`
	Italic        bool            `json:"italic,omitempty"`
	Underlined    bool            `json:"underlined,omitempty"`
	Strikethrough bool            `json:"strikethrough,omitempty"`
	Obfuscated    bool            `json:"obfuscated,omitempty"`
	Extra         []TextComponent `json:"extra,omitempty"`
}

// legacyColors maps each legacy colour code to its text-component colour name.
var legacyColors = map[rune]string{
	'0': "black", '1': "dark_blue", '2': "dark_green", '3': "dark_aqua",
	'4': "dark_red", '5': "dark_purple", '6': "gold", '7': "gray",
	'8': "dark_gray", '9': "blue", 'a': "green", 'b': "aqua",
	'c': "red", 'd': "light_purple", 'e': "yellow", 'f': "white",
}

// legacyStyle is the style the codes read so far give the text after them.
type legacyStyle struct {
	color                                               string
	bold, italic, underlined, strikethrough, obfuscated bool
}

// LegacyText converts text carrying Minecraft's legacy § formatting codes into a
// text component: an empty root whose extra holds one child per run of equally
// styled text. The codes are read as the Java Edition client reads a server's
// MOTD: a code is case-insensitive, a colour code sets the colour and clears the
// formats, k, l, m, n and o add obfuscated, bold, strikethrough, underlined and
// italic, any other code is dropped with its §, and so is a trailing §. A line
// break stays in the text and the style carries over it, and r resets to the
// style its line began with: none on the first line. The client also restarts
// that style where it wraps a long line by itself, which this does not follow,
// as the wrap point depends on the client's font.
func LegacyText(s string) TextComponent {
	var root TextComponent
	var style, run, lineStart legacyStyle
	var text strings.Builder
	flush := func() {
		if text.Len() > 0 {
			root.Extra = append(root.Extra, TextComponent{
				Text:          text.String(),
				Color:         run.color,
				Bold:          run.bold,
				Italic:        run.italic,
				Underlined:    run.underlined,
				Strikethrough: run.strikethrough,
				Obfuscated:    run.obfuscated,
			})
			text.Reset()
		}
	}
	runes := []rune(s)
	for i := 0; i < len(runes); i++ {
		if runes[i] != '§' {
			if style != run {
				flush()
				run = style
			}
			text.WriteRune(runes[i])
			if runes[i] == '\n' {
				lineStart = style
			}
			continue
		}
		i++
		if i == len(runes) {
			break
		}
		code := unicode.ToLower(runes[i])
		if color, ok := legacyColors[code]; ok {
			style = legacyStyle{color: color}
			continue
		}
		switch code {
		case 'k':
			style.obfuscated = true
		case 'l':
			style.bold = true
		case 'm':
			style.strikethrough = true
		case 'n':
			style.underlined = true
		case 'o':
			style.italic = true
		case 'r':
			style = lineStart
		}
	}
	flush()
	return root
}
