"""Render a frame of InterCompute's bundled GPU turntable in Blender."""
import argparse
import math
import sys

import bpy
from mathutils import Vector


def material(name, color, metallic, roughness):
    surface = bpy.data.materials.new(name)
    surface.use_nodes = True
    shader = surface.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*color, 1)
    shader.inputs["Metallic"].default_value = metallic
    shader.inputs["Roughness"].default_value = roughness
    return surface


def block(name, location, dimensions, surface, bevel=0.025):
    bpy.ops.mesh.primitive_cube_add(size=1, location=location)
    obj = bpy.context.object
    obj.name = name
    obj.dimensions = dimensions
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    obj.data.materials.append(surface)
    modifier = obj.modifiers.new("Rounded edges", "BEVEL")
    modifier.width = bevel
    modifier.segments = 3
    obj.modifiers.new("Weighted normals", "WEIGHTED_NORMAL")
    return obj


def point_at(obj, target):
    obj.rotation_euler = (Vector(target) - obj.location).to_track_quat("-Z", "Y").to_euler()


def area(location, power, color, size):
    bpy.ops.object.light_add(type="AREA", location=location)
    light = bpy.context.object
    light.data.energy = power
    light.data.color = color
    light.data.shape = "DISK"
    light.data.size = size
    point_at(light, (0, 0, 0))


def build_scene(frame):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    board = material("Indigo circuit board", (0.032, 0.018, 0.13), 0.45, 0.33)
    brass = material("Brushed gold", (0.7, 0.35, 0.08), 0.76, 0.27)
    ceramic = material("Pale ceramic", (0.62, 0.68, 0.84), 0.28, 0.25)
    dark = material("Graphite", (0.024, 0.029, 0.06), 0.56, 0.31)
    ground = material("Slate", (0.044, 0.05, 0.10), 0.05, 0.38)
    block("Board", (0, 0, 0), (4.6, 3.0, 0.16), board, 0.10)
    block("Chip housing", (0, 0, 0.18), (1.85, 1.85, 0.24), dark, 0.09)
    block("Chip cap", (0, 0, 0.34), (1.52, 1.52, 0.10), ceramic, 0.06)
    for offset in (-0.62, -0.44, -0.26, -0.08, 0.10, 0.28, 0.46, 0.64):
        for side in (-1, 1):
            block("Gold trace", (side * 1.36, offset, 0.085), (0.98, 0.038, 0.018), brass, 0.006)
            block("Gold pin", (side * 1.01, offset, 0.14), (0.24, 0.077, 0.05), brass, 0.01)
    for x in (-1.9, 1.9):
        for y in (-1.1, 1.1):
            block("Memory module", (x, y, 0.17), (0.46, 0.37, 0.18), ceramic)
    block("Stage", (0, 0, -0.20), (200, 200, 0.20), ground)
    area((2, -4, 6), 650, (0.72, 0.78, 1.0), 5)
    area((-3, 3, 4), 800, (0.50, 0.30, 1.0), 4)
    area((3, 3, 2), 420, (1.0, 0.58, 0.25), 3)
    azimuth = math.radians(-62) + (frame - 1) * math.tau / 60
    bpy.ops.object.camera_add(location=(7.2 * math.cos(azimuth), 7.2 * math.sin(azimuth), 5.7))
    camera = bpy.context.object
    point_at(camera, (0, 0, 0))
    camera.data.type = "ORTHO"
    camera.data.ortho_scale = 6.4
    scene = bpy.context.scene
    scene.camera = camera
    scene.frame_set(frame)
    return scene


def render(frame, destination, input_scene=None):
    if input_scene:
        bpy.ops.wm.open_mainfile(filepath=input_scene, load_ui=False, use_scripts=False)
        scene = bpy.context.scene
        if not scene.camera:
            raise ValueError("The scene needs a camera")
        scene.render.use_compositing = False
        scene.render.use_sequencer = False
        scene.frame_set(frame)
    else:
        scene = build_scene(frame)
    scene.render.engine = "CYCLES"
    preferences = bpy.context.preferences.addons["cycles"].preferences
    preferences.compute_device_type = "CUDA"
    preferences.refresh_devices()
    cuda_devices = [device for device in preferences.devices if device.type == "CUDA"]
    if not cuda_devices:
        raise RuntimeError("Blender Cycles requires an NVIDIA CUDA device")
    selected = cuda_devices[0]
    for device in preferences.devices:
        device.use = device.id == selected.id
    print(f"Cycles GPU: {selected.name}", flush=True)
    scene.cycles.device = "GPU"
    scene.cycles.samples = 16
    scene.cycles.use_denoising = True
    scene.render.resolution_x = 640
    scene.render.resolution_y = 360
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.filepath = destination
    bpy.ops.render.render(write_still=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("frame", type=int, choices=range(1, 10001))
    parser.add_argument("output")
    parser.add_argument("--scene")
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    render(args.frame, args.output, args.scene)
