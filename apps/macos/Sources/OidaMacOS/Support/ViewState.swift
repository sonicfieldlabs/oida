import SwiftUI

// macOS 27 Command Line Tools provide the SwiftUI.State property wrapper
// without the separate SwiftUIMacros plug-in. Select the wrapper explicitly.
typealias ViewState<Value> = SwiftUI.State<Value>
