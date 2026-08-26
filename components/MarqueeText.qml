// Horizontal "carousel" text: statically clipped at rest, then glides through
// its full content while hovered (or force-activated) — but only when the text
// actually overflows. Pure presentational: colors/fonts are injected by the
// container, matching Chip/TaskCard conventions.

import QtQuick

Item {
  id: root

  property string text: ""
  property color textColor: "#ffffff"
  property string fontFamily: "sans-serif"
  property int fontSize: 13
  // Extra trigger beyond hover (e.g. keep the card's keyboard selection readable).
  property bool active: false

  readonly property bool hovered: hover.hovered
  readonly property bool overflowing: metrics.width > width
  readonly property bool scrolling: (hovered || active) && overflowing

  implicitHeight: Math.max(1, metrics.height)
  clip: true

  TextMetrics {
    id: metrics
    font.family: root.fontFamily
    font.pixelSize: root.fontSize
    text: root.text
  }

  Text {
    id: label
    anchors.verticalCenter: parent.verticalCenter
    x: 0
    text: root.text
    textFormat: Text.PlainText
    color: root.textColor
    font.family: root.fontFamily
    font.pixelSize: root.fontSize
  }

  // Hold at rest, glide until the text end clears the right edge, linger,
  // then loop. Speed scales with distance so long tasks stay readable.
  SequentialAnimation {
    id: scroller
    running: root.scrolling
    loops: Animation.Infinite

    PauseAnimation { duration: 700 }
    NumberAnimation {
      target: label
      property: "x"
      from: 0
      to: root.width - metrics.width
      duration: Math.max(1600, Math.abs(root.width - metrics.width) * 16)
      easing.type: Easing.Linear
    }
    PauseAnimation { duration: 500 }
  }

  // Snap back to the start whenever the carousel stops.
  onScrollingChanged: if (!root.scrolling) label.x = 0

  HoverHandler { id: hover }
}
