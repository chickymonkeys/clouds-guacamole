import QtQuick

// Stand-in for Omarchy's KeyboardPanel, which needs layer shell and so can't be created
// off-screen. It keeps the part the widget relies on: `content` is built the first time the
// panel opens or ensureContent() asks for it, and stays built after.
Item {
  id: root
  property var anchorItem: null
  property var owner: null
  property var bar: null
  property bool open: false
  property Item focusTarget: null
  property int contentWidth: 0
  property int contentHeight: 0
  property Component content: null
  property bool contentRequested: false
  readonly property Item loadedContent: contentLoader.item

  function ensureContent() {
    if (content) contentRequested = true
    return contentLoader.item
  }
  function fittedContentWidth(width, cap) { return width }
  function fittedContentHeight(height, cap) { return height }
  onOpenChanged: if (open && content) contentRequested = true

  Loader {
    id: contentLoader
    width: 430
    height: 600
    active: !!root.content && (root.open || root.contentRequested)
    sourceComponent: root.content
  }
}
