// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
mod alignment;
pub(crate) use alignment::WindowAlignment;

pub mod move_grab;
pub use move_grab::MoveSurfaceGrab;

pub mod resize_grab;
pub use resize_grab::ResizeSurfaceGrab;
