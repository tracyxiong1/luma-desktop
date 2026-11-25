fn main() {
    // wayland-scanner opens these XML files directly from its procedural macros.
    println!("cargo:rerun-if-changed=../../protocols");
}
