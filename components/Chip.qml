// Small rounded label chip used for due times, +projects, @contexts,
// priority and created dates on task cards. Pure presentational — theming
// is injected by the owning card so chips follow the bar's foreground.

import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Rectangle {
  id: chip

  property string label: ""
  // Accent hue for tinted chips (projects blue, contexts violet, priority
  // amber, due red/green). Untinted chips fall back to a neutral fill.
  property color tint: Commons.Color.foreground
  property bool tinted: false
  property bool bold: false

  // Injected by the container card.
  property color fg: Commons.Color.foreground
  property color dim: Qt.alpha(Commons.Color.foreground, 0.62)
  property string fontFamily: Style.font.family

  radius: 4
  color: tinted ? Qt.rgba(tint.r, tint.g, tint.b, 0.14) : Qt.rgba(fg.r, fg.g, fg.b, 0.10)
  implicitWidth: chipLabel.implicitWidth + Style.space(16)
  implicitHeight: chipLabel.implicitHeight + Style.space(10)

  Text {
    id: chipLabel
    anchors.centerIn: parent
    text: chip.label
    textFormat: Text.PlainText
    color: chip.tinted ? chip.tint : chip.dim
    font.family: chip.fontFamily
    font.pixelSize: Style.font.caption
    font.bold: chip.bold
  }
}
