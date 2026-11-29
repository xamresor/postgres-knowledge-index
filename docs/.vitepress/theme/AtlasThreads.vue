<template>
  <canvas ref="canvas" class="atlas-threads" aria-hidden="true" />
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

// Wider top coverage and longer horizontal sweeps. Does not affect sources="top".
const STRETCH = 1.28

const props = withDefaults(defineProps<{
  variant?: number
  density?: number
  sources?: 'top' | 'around'
}>(), {
  sources: 'around',
})

const canvas = ref<HTMLCanvasElement | null>(null)
let dispose = () => {}

const presets = [
  { name: 'Folded silk', desktop: 14, mobile: 9 },
  { name: 'Aurora veils', desktop: 26, mobile: 16 },
  { name: 'Neural signals', desktop: 60, mobile: 36 },
  { name: 'Slow braids', desktop: 48, mobile: 30 },
  { name: 'Comet procession', desktop: 32, mobile: 20 },
  { name: 'Silken tide', desktop: 84, mobile: 42 },
  { name: 'Moving constellations', desktop: 40, mobile: 24 },
  { name: 'Liquid glass', desktop: 18, mobile: 11 },
  { name: 'Magnetic contours', desktop: 64, mobile: 36 },
  { name: 'Bending data rain', desktop: 60, mobile: 32 },
  { name: 'Neural comets', desktop: 84, mobile: 48 },
] as const

onMounted(() => {
  if (!canvas.value) return

  type GL = WebGLRenderingContext | WebGL2RenderingContext
  type RGB = [number, number, number]
  type LowerGuide = [number, number, number]
  type DrawBatch = {
    vertexByteOffset: number
    indexByteOffset: number
    count: number
  }

  const surface = canvas.value
  const hero = surface.closest<HTMLElement>('section.atlas-hero')
  if (!hero) return

  const previousPosition = hero.style.position
  const previousIsolation = hero.style.isolation
  const changedPosition = getComputedStyle(hero).position === 'static'

  if (changedPosition) hero.style.position = 'relative'
  hero.style.isolation = 'isolate'
  hero.insertBefore(surface, hero.firstChild)

  const root = document.documentElement
  const motion = matchMedia('(prefers-reduced-motion: reduce)')
  const segments = 144
  const observed = new Set<Element>()
  const uniforms: Record<string, WebGLUniformLocation | null> = {}
  const headline = { x: 0, y: 0, rx: 1, ry: 1, visible: false }

  // These measurements select the lower curves' control points.
  // They never displace a curve or mask a button after it is drawn.
  const lowerLeft: LowerGuide = [0.3, 0.75, 400]
  const lowerRight: LowerGuide = [0.3, 0.75, 400]

  const clearanceSelector = [
    '.atlas-node',
    '.atlas-nodes > *',
    '[data-atlas-node]',
    '[class*="__node"]',
    '[class*="-node"]',
    '.atlas-pill',
    '.atlas-pills > *',
    'button',
    'a[href]',
    '[role="button"]',
  ].join(', ')

  let disposed = false
  let lost = false
  let live = false
  let dark = root.classList.contains('dark')
  let gl: GL | null = null
  let webgl2 = false
  let selected = resolveVariant()

  let width = 1
  let height = 1
  let hubX = 0
  let hubY = 0
  let pixelX = 1
  let pixelY = 1
  let threadCount = 0
  let indexCount = 0
  let elapsed = 0
  let lastTime = 0
  let frame = 0
  let layoutFrame = 0

  let program: WebGLProgram | null = null
  let vertexBuffer: WebGLBuffer | null = null
  let indexBuffer: WebGLBuffer | null = null
  let pathAttribute = -1
  let dprQuery: MediaQueryList | null = null
  let batches: DrawBatch[] = []

  setLive(false)

  function setLive(value: boolean) {
    live = value
    hero!.classList.toggle('atlas-hero--live', value)
    surface.style.visibility = value ? 'visible' : 'hidden'
  }

  function resolveVariant(): number {
    const value = props.variant !== undefined
      ? props.variant
      : Number(new URLSearchParams(window.location.search).get('threads'))

    return Number.isInteger(value) && value >= 1 && value <= presets.length
      ? value
      : 11
  }

  function perimeterLength(span: number) {
    const cornerRadius = Math.min(36, span * 0.12, height * 0.05)
    const startX = Math.max(span * 0.08, span * (1 - 0.605 * STRETCH))
    const topRun = Math.max(1, span + 28 - cornerRadius - startX)
    const sideStartY = -28 + cornerRadius
    const sideRun = Math.max(1, height + 28 - sideStartY)

    return topRun + cornerRadius * Math.PI / 2 + sideRun
  }

  function requestedCount() {
    const preset = presets[selected - 1]
    const base = width < 640 ? preset.mobile : preset.desktop
    const density = Number.isFinite(props.density)
      ? Math.max(0, props.density!)
      : 1

    let scale = 1

    if (props.sources === 'around') {
      const leftSpan = Math.max(1, hubX)
      const rightSpan = Math.max(1, width - hubX)

      // Match the existing fan's number of origins per edge pixel.
      scale = Math.max(
        perimeterLength(leftSpan) / (leftSpan * 0.64),
        perimeterLength(rightSpan) / (rightSpan * 0.64),
      )
    }

    return Math.max(2, Math.min(4096, Math.round(base * density * scale)))
  }

  function palette(): { left: RGB; right: RGB; hub: RGB } {
    return dark
      ? {
          left: [0.49, 0.055, 1],
          right: [1, 0.24, 0.015],
          hub: [1, 0.035, 0.56],
        }
      : {
          left: [0.43, 0.18, 0.74],
          right: [0.83, 0.32, 0.08],
          hub: [0.76, 0.12, 0.48],
        }
  }

  // PRESET is compiled into each shader.
  const vertexBody = `
    precision highp float;

    ATTRIBUTE vec4 aPath;

    uniform vec2 uSize;
    uniform vec2 uHub;
    uniform float uTime;
    uniform float uCount;
    uniform float uAround;
    uniform float uStretch;
    uniform vec3 uLowerLeft;
    uniform vec3 uLowerRight;

    VARYING_OUT vec4 vPath;
    VARYING_OUT vec4 vShape;
    VARYING_OUT vec3 vPosition;

    const float PI = 3.14159265359;
    const float TAU = 6.28318530718;

    float hash(float n) {
      return fract(sin(n * 127.1 + 311.7) * 43758.5453);
    }

    float threadID(float u) {
      return floor(u * max(1.0, uCount - 1.0) + 0.5);
    }

    float braidPhase(float t, float u, float side) {
      float id = threadID(u);
      float group = floor(id / 3.0);
      float lane = mod(id, 3.0);
      return t * 21.0 - uTime * 0.22 +
        lane * TAU / 3.0 + group * 0.38 + side * 0.4;
    }

    // Height of the second cubic control point needed to pass below
    // a measured clearance at one horizontal position.
    float clearanceControl(
      float at,
      float sourceY,
      float firstY,
      float floorY
    ) {
      float q = 1.0 - at;
      float w0 = q * q * q;
      float w1 = 3.0 * q * q * at;
      float w2 = max(0.0001, 3.0 * q * at * at);

      return uHub.y + (
        floorY - uHub.y -
        w0 * (sourceY - uHub.y) -
        w1 * (firstY - uHub.y)
      ) / w2;
    }

    vec2 path(float t, float u, float side) {
      float id = threadID(u);
      float seed = hash(u * 113.0 + side * 17.0);
      float fan = u;

      #if PRESET == 3 || PRESET == 11
        float group = floor(id / 3.0);
        float groups = max(1.0, ceil(uCount / 3.0) - 1.0);
        float parent = group / groups;
        fan = mix(u, parent, smoothstep(0.30, 0.84, t) * 0.88);
      #elif PRESET == 4
        float group = floor(id / 3.0);
        float groups = max(1.0, ceil(uCount / 3.0) - 1.0);
        fan = group / groups;
      #elif PRESET == 9
        fan = pow(u, 0.78);
      #endif

      float span = max(
        1.0,
        side < 0.0 ? uHub.x : uSize.x - uHub.x
      );

      vec2 p0;
      vec2 p1;
      vec2 p2;

      if (uAround < 0.5) {
        // Keep the original top-only geometry unchanged.
        p0 = vec2(
          uHub.x + side * span * (1.035 - 0.64 * pow(fan, 3.6)),
          -28.0 - fan * 40.0
        );
        p1 = vec2(
          uHub.x + side * span * (1.025 - 0.50 * fan * fan),
          uHub.y * (0.84 - 0.67 * fan)
        );
        p2 = vec2(
          uHub.x + side * span * (0.59 - 0.26 * fan),
          uHub.y * (1.015 - 0.20 * fan)
        );

        #if PRESET == 2
          p1.y *= 0.82;
          p2.y -= 10.0 * sin(fan * PI);
        #elif PRESET == 9
          p1.x = uHub.x + side * span * (1.08 - 0.35 * fan);
          p1.y = uHub.y * (0.88 - 0.70 * fan);
          p2.x = uHub.x + side * span * (0.66 - 0.30 * fan);
          p2.y = uHub.y * (1.04 - 0.14 * fan);
        #elif PRESET == 10
          p1.x = p0.x;
          p1.y = uHub.y * (0.66 - 0.23 * fan);
          p2.x = uHub.x + side * span * (0.30 - 0.09 * fan);
          p2.y = uHub.y * 0.985;
        #endif
      } else {
        // One ordered perimeter, rather than independently spawned fans:
        // inner top edge -> rounded corner -> entire side -> bottom corner.
        float pad = 28.0;
        float cornerRadius = min(
          36.0,
          min(span * 0.12, uSize.y * 0.05)
        );
        float startX = max(
          span * 0.08,
          span * (1.0 - 0.605 * uStretch)
        );
        float cornerX = span + pad - cornerRadius;
        float cornerY = -pad + cornerRadius;
        float topRun = max(1.0, cornerX - startX);
        float cornerRun = cornerRadius * PI * 0.5;
        float sideRun = max(1.0, uSize.y + pad - cornerY);
        float perimeter = topRun + cornerRun + sideRun;
        float along = u * perimeter;

        float localX;
        float sourceY;
        float topFan = 0.0;

        if (along <= topRun) {
          float topProgress = along / topRun;
          localX = mix(startX, cornerX, topProgress);
          sourceY = -pad;
          topFan = 1.0 - topProgress;
        } else if (along < topRun + cornerRun) {
          float turn = (
            along - topRun
          ) / max(cornerRun, 0.0001) * PI * 0.5;

          localX = cornerX + cornerRadius * sin(turn);
          sourceY = cornerY - cornerRadius * cos(turn);
        } else {
          localX = span + pad;
          sourceY = cornerY + along - topRun - cornerRun;
        }

        p0 = vec2(uHub.x + side * localX, sourceY);

        float topFirstX = span * (
          1.025 - 0.50 * topFan * topFan +
          (uStretch - 1.0) * 0.25
        );
        float topSecondX = span *
          (0.59 - 0.26 * topFan) * uStretch;

        vec2 upperFirst = vec2(
          uHub.x + side * topFirstX,
          uHub.y * (0.84 - 0.67 * topFan)
        );
        vec2 upperSecond = vec2(
          uHub.x + side * topSecondX,
          uHub.y * (1.015 - 0.20 * topFan)
        );

        // Side origins gradually flatten into the open band at hub height.
        float sideProgress = smoothstep(
          0.0,
          max(1.0, uHub.y),
          sourceY
        );
        vec2 middleFirst = vec2(
          uHub.x + side * span *
            min(0.98, 0.79 + (uStretch - 1.0) * 0.18),
          uHub.y - min(10.0, uHub.y * 0.025)
        );
        vec2 middleSecond = vec2(
          uHub.x + side * span *
            min(0.72, 0.49 + (uStretch - 1.0) * 0.25),
          uHub.y - min(3.0, uHub.y * 0.008)
        );

        p1 = mix(upperFirst, middleFirst, sideProgress);
        p2 = mix(upperSecond, middleSecond, sideProgress);

        if (sourceY > uHub.y) {
          float below = sourceY - uHub.y;
          float lowerDepth = max(1.0, uSize.y - uHub.y);
          float lowerProgress = clamp(below / lowerDepth, 0.0, 1.0);
          vec3 guide = side < 0.0 ? uLowerLeft : uLowerRight;

          // A complete cubic below the lower content, with a nearly vertical
          // final tangent. There are no intermediate gates or joined segments.
          float firstY = sourceY -
            min(below * 0.18, lowerDepth * 0.12);
          // the last control point sits outside the outer nodes, just under the hub's height, so the lower
          // threads sweep up the sides and come in nearly level, past Frontend/Docs, never through the middle
          float secondY = uHub.y + min(below * 0.08, 22.0);


          vec2 lowerFirst = vec2(
            p0.x + side * span * (uStretch - 1.0) * 0.16,
            firstY
          );
          // arrive from below-left / below-right, beside the API node, not straight up through it
          vec2 lowerSecond = vec2(uHub.x + side * span * 0.62, secondY);

          // A narrow, continuous change of arrival angle leaves only a few
          // transitional crossings between the horizontal and lower sheets.
          float transition = max(22.0, min(48.0, lowerDepth * 0.10));
          float lowerBlend = smoothstep(0.0, transition, below);

          p1 = mix(p1, lowerFirst, lowerBlend);
          p2 = mix(p2, lowerSecond, lowerBlend);

          // Keep adjacent lower fibres subtly distinct without moving origins.
          float spread = sin(lowerProgress * PI) *
            (fan - u) * min(8.0, lowerDepth * 0.02);
          p1.y += spread * lowerBlend;
        }

        #if PRESET == 2
          float upperWeight = 1.0 - sideProgress;
          p1.y *= 1.0 - 0.18 * upperWeight;
          p2.y -= 10.0 * sin(topFan * PI) * upperWeight;
        #endif
      }

      float s = 1.0 - t;
      vec2 position =
        s * s * s * p0 +
        3.0 * s * s * t * p1 +
        3.0 * s * t * t * p2 +
        t * t * t * uHub;

      vec2 tangent =
        3.0 * s * s * (p1 - p0) +
        6.0 * s * t * (p2 - p1) +
        3.0 * t * t * (uHub - p2);
      vec2 normal = vec2(-tangent.y, tangent.x);
      normal /= max(length(normal), 0.0001);

      float envelope = sin(PI * t);
      envelope *= envelope;
      float vertical = min(32.0, uHub.y * 0.09);
      float horizontal = min(31.0, uSize.x * 0.035);

      #if PRESET == 1
        float fold = sin(t * 7.6 + fan * 5.1 - uTime * 0.17);
        float swell = sin(t * 3.8 - fan * 3.0 + uTime * 0.12);
        position += normal * envelope * vertical * (
          fold * 0.62 + swell * 0.38
        );
        position.x += side * horizontal * envelope *
          0.22 * sin(t * 5.0 + fan * 4.0 + uTime * 0.11);
      #elif PRESET == 2
        float pleat = sin(t * 29.0 + fan * 13.0 - uTime * 0.24);
        float billow = sin(t * 5.2 + fan * 5.6 + uTime * 0.14);
        position.y += envelope * vertical * (
          0.62 * billow + 0.23 * pleat
        );
        position.x += side * envelope * horizontal *
          0.26 * sin(t * 8.0 + fan * 7.0 - uTime * 0.12);
      #elif PRESET == 3
        position += normal * envelope * (
          2.6 * sin(t * 10.0 + fan * 8.0 + uTime * 0.12) +
          0.8 * sin(t * 23.0 + seed * 6.0)
        );
      #elif PRESET == 4
        float phase = braidPhase(t, u, side);
        float radius = min(10.0, uSize.x * 0.014);
        position += normal * envelope * radius * sin(phase);
        position.x += side * envelope * radius * 0.24 * cos(phase);
      #elif PRESET == 5
        position += normal * envelope * 4.0 *
          sin(t * 6.0 + seed * 5.0 + uTime * 0.13);
      #elif PRESET == 6
        float wave = t * 11.5 - uTime * 0.20 + fan * 0.65;
        position.y += envelope * vertical * (
          sin(wave) + 0.22 * sin(wave * 2.0 + fan)
        );
        position.x += side * envelope * horizontal * 0.34 *
          sin(t * 5.7 - uTime * 0.10 + fan * 0.9);
      #elif PRESET == 7
        position += normal * envelope * 5.0 *
          sin(t * 5.5 + fan * 7.0 + uTime * 0.10);
      #elif PRESET == 8
        position += normal * envelope * vertical * (
          0.58 * sin(t * 9.0 - uTime * 0.16 + seed * 5.0) +
          0.30 * sin(t * 16.0 + uTime * 0.10 + fan * 4.0)
        );
      #elif PRESET == 9
        float bend = sin(t * PI + fan * 1.5 + uTime * 0.12);
        position += normal * envelope * vertical *
          bend * (0.28 + fan * 0.38);
      #elif PRESET == 10
        position.x += side * envelope * 3.0 *
          sin(t * 4.0 + fan * 4.0 + uTime * 0.09);
      #elif PRESET == 11
        position += normal * envelope * (
          2.0 * sin(t * 10.0 + fan * 8.0 + uTime * 0.07) +
          0.65 * sin(t * 23.0 + seed * 6.0)
        );
      #endif

      return position;
    }

    void main() {
      float t = aPath.x;
      float edge = aPath.y;
      float u = aPath.z;
      float side = aPath.w;
      float id = threadID(u);
      float seed = hash(u * 113.0 + side * 17.0);

      vec2 position = path(t, u, side);
      float before = max(0.0, t - 0.001);
      float after = min(1.0, t + 0.001);
      vec2 tangent = (
        path(after, u, side) - path(before, u, side)
      ) / max(after - before, 0.0001);
      float speed = max(length(tangent), 1.0);
      vec2 normal = vec2(-tangent.y, tangent.x) / speed;

      float radius = 0.45;
      float depth = 1.0;

      #if PRESET == 1
        float fold = t * 7.6 + u * 5.1 - uTime * 0.17;
        depth = 0.5 + 0.5 * cos(fold);
        radius = max(
          0.55,
          (5.0 + 9.0 * seed) *
          (0.62 + 0.38 * depth) *
          (1.0 - 0.97 * smoothstep(0.65, 1.0, t))
        );
      #elif PRESET == 2
        radius = max(
          0.5,
          (3.5 + 5.0 * seed) * (1.0 - 0.95 * pow(t, 5.0))
        );
        depth = 0.5 + 0.5 *
          sin(t * 29.0 + u * 13.0 - uTime * 0.24);
      #elif PRESET == 3
        radius = 0.32 + 0.19 * seed;
      #elif PRESET == 4
        depth = 0.5 + 0.5 * cos(braidPhase(t, u, side));
        radius = mix(0.48, 1.32, depth) *
          (1.0 - 0.55 * smoothstep(0.82, 1.0, t));
      #elif PRESET == 5
        float head = fract(uTime * (0.026 + seed * 0.017) + seed);
        float headDistance = (t - head) / 0.012;
        float droplet = exp(-0.5 * headDistance * headDistance);
        radius = 0.34 + droplet * (2.2 + seed * 1.4);
      #elif PRESET == 6
        radius = 0.36 + 0.22 * seed;
      #elif PRESET == 7
        radius = 0.24 + 0.14 * seed;
      #elif PRESET == 8
        float bulge = 0.5 + 0.5 *
          sin(t * 12.0 - uTime * 0.19 + seed * 8.0);
        radius = max(
          0.5,
          (2.8 + 4.7 * seed) * (0.63 + 0.55 * bulge) *
          (1.0 - 0.94 * pow(t, 4.0))
        );
        depth = bulge;
      #elif PRESET == 9
        float major = 1.0 - step(0.5, mod(id, 5.0));
        radius = mix(0.30, 0.80, major);
        depth = major;
      #elif PRESET == 10
        radius = 0.58 + 0.42 * seed;
      #elif PRESET == 11
        radius = 0.34 + 0.15 * seed;
      #endif

      float extent = radius + 7.0;
      #if PRESET == 7
        extent = 10.0;
      #elif PRESET == 11
        extent = 11.0;
      #endif

      vec2 expanded = position + normal * edge * extent;
      vPath = vec4(t, seed, side, u);
      vShape = vec4(edge * extent, radius, depth, extent);
      vPosition = vec3(expanded, speed);

      vec2 clip = expanded / uSize * 2.0 - 1.0;
      gl_Position = vec4(clip.x, -clip.y, 0.0, 1.0);
    }
  `

  const fragmentBody = `
    precision FRAGMENT_PRECISION float;

    VARYING_IN vec4 vPath;
    VARYING_IN vec4 vShape;
    VARYING_IN vec3 vPosition;

    uniform vec2 uSize;
    uniform vec2 uHub;
    uniform vec2 uPixelRatio;
    uniform vec4 uHeadline;
    uniform float uHasHeadline;
    uniform float uTime;
    uniform float uDark;
    uniform float uAround;
    uniform vec3 uLeft;
    uniform vec3 uRight;
    uniform vec3 uPink;

    float gaussian(float x, float sigma) {
      float q = x / max(sigma, 0.0001);
      return exp(-0.5 * q * q);
    }

    float coverage(float distance, float radius, float aa) {
      return 1.0 - smoothstep(
        max(0.0, radius - aa * 0.5),
        radius + aa * 0.5,
        distance
      );
    }

    void main() {
      float t = clamp(vPath.x, 0.0, 1.0);
      float seed = vPath.y;
      float side = vPath.z;
      float u = vPath.w;
      float signedDistance = vShape.x;
      float distance = abs(signedDistance);
      float radius = vShape.y;
      float depth = vShape.z;
      float extent = vShape.w;
      float pathSpeed = max(vPosition.z, 1.0);
      float aa = 1.0 / min(uPixelRatio.x, uPixelRatio.y);
      float alongAA = aa / pathSpeed;

      #ifdef HAS_DERIVATIVES
        aa = max(fwidth(signedDistance), aa * 0.65);
        alongAA = max(fwidth(vPath.x), alongAA * 0.65);
      #endif

      float core = coverage(distance, radius, aa);
      float halo = gaussian(distance, radius + 1.7);
      float alpha = 0.0;
      float whitening = 0.0;
      float brightness = 1.0;

      #if PRESET == 1
        float crossSection = signedDistance / max(radius, 0.1);
        float fold = t * 7.6 + u * 5.1 - uTime * 0.17;
        float sheen = pow(
          max(0.0, 0.5 + 0.5 * cos(crossSection * 3.4 + fold)),
          5.0
        );
        float hem = gaussian(
          abs(signedDistance) - radius * 0.88,
          max(0.35, aa * 0.65)
        ) * core;
        float crease = gaussian(
          crossSection - 0.32 * sin(fold),
          0.15
        );
        alpha = core * mix(0.075, 0.11, uDark) *
          (0.65 + sheen * 1.65) * (1.0 - crease * 0.36);
        alpha += hem * mix(0.08, 0.17, uDark);
        alpha += halo * mix(0.006, 0.015, uDark);
        whitening = sheen * 0.18 * uDark;
        brightness = 0.82 + 0.18 * depth;
      #elif PRESET == 2
        float across = signedDistance / max(radius, 0.1);
        float ribs = pow(
          0.5 + 0.5 * sin(t * 158.0 + u * 17.0 - uTime * 0.18),
          7.0
        );
        float curtain = core * (
          0.28 + 0.72 * pow(clamp(0.5 + across * 0.5, 0.0, 1.0), 2.0)
        );
        float hem = gaussian(
          signedDistance - radius * 0.72,
          max(0.4, aa)
        );
        alpha = curtain * mix(0.055, 0.09, uDark) *
          (0.55 + depth * 0.60);
        alpha += hem * mix(0.075, 0.15, uDark);
        alpha += core * ribs * mix(0.022, 0.04, uDark);
        alpha += halo * mix(0.004, 0.013, uDark);
        whitening = ribs * 0.09 * uDark;
      #elif PRESET == 3
        float centre = fract(uTime * (0.041 + seed * 0.014) + seed);
        float packet = gaussian(t - centre, 0.012 + seed * 0.006);
        float tail = gaussian(t - centre + 0.026, 0.032) *
          (1.0 - smoothstep(centre, centre + 0.006, t));
        float echoCentre = fract(centre + 0.49);
        float echo = gaussian(t - echoCentre, 0.008) * 0.35;
        float signal = packet + tail * 0.24 + echo;
        alpha = core * mix(0.095, 0.15, uDark);
        alpha += signal * (
          core * mix(0.45, 0.78, uDark) +
          halo * mix(0.025, 0.085, uDark)
        );
        whitening = packet * 0.36 * uDark;
      #elif PRESET == 4
        float under = mix(0.28, 1.0, depth);
        float highlight = gaussian(
          signedDistance + radius * 0.30,
          max(0.28, radius * 0.30)
        );
        alpha = core * mix(0.23, 0.39, uDark) * under;
        alpha += highlight * mix(0.06, 0.17, uDark) * depth;
        alpha += halo * mix(0.008, 0.024, uDark) * under;
        whitening = depth * 0.18 * uDark;
        brightness = 0.65 + depth * 0.35;
      #elif PRESET == 5
        float centre = fract(uTime * (0.026 + seed * 0.017) + seed);
        float head = gaussian(t - centre, 0.011);
        float behind = max(0.0, centre - t);
        float tail = exp(-behind / (0.045 + seed * 0.055)) *
          (1.0 - smoothstep(centre, centre + 0.005, t));
        float trailCore = gaussian(distance, 0.55 + tail * 0.35);
        alpha = gaussian(distance, 0.45) * mix(0.025, 0.045, uDark);
        alpha += tail * trailCore * mix(0.25, 0.48, uDark);
        alpha += head * (
          core * mix(0.40, 0.72, uDark) +
          halo * mix(0.025, 0.09, uDark)
        );
        whitening = head * 0.52 * uDark;
      #elif PRESET == 6
        float wave = t * 11.5 - uTime * 0.20 + u * 0.65;
        float crest = pow(0.5 + 0.5 * sin(wave), 7.0);
        alpha = core * mix(0.20, 0.34, uDark) *
          (0.65 + crest * 0.70);
        alpha += halo * mix(0.007, 0.021, uDark) *
          (0.7 + crest);
        whitening = crest * 0.12 * uDark;
      #elif PRESET == 7
        float phase = fract(t * 4.0 - uTime * 0.065 + seed);
        float along = min(phase, 1.0 - phase) * pathSpeed / 4.0;
        float starRadius = 0.85 + seed * 0.65;
        float star = gaussian(along, starRadius) *
          gaussian(distance, starRadius);
        float glow = gaussian(along, 3.0) * gaussian(distance, 2.5);
        float rare = smoothstep(0.68, 0.95, seed);
        float cross = (
          gaussian(along, 0.55) * gaussian(distance, 3.0) +
          gaussian(along, 3.7) * gaussian(distance, 0.45)
        ) * rare;
        alpha = core * mix(0.055, 0.085, uDark);
        alpha += star * mix(0.63, 0.87, uDark);
        alpha += glow * mix(0.025, 0.07, uDark);
        alpha += cross * mix(0.10, 0.19, uDark);
        whitening = star * 0.58 * uDark;
      #elif PRESET == 8
        float across = signedDistance / max(radius, 0.1);
        float body = sqrt(max(0.0, 1.0 - across * across));
        float highlight = gaussian(
          across + 0.34 + 0.08 * sin(t * 8.0 - uTime * 0.12),
          0.12
        );
        float rim = gaussian(abs(across) - 0.82, 0.09);
        float caustic = pow(
          0.5 + 0.5 * sin(t * 22.0 - uTime * 0.17 + seed * 7.0),
          9.0
        );
        alpha = core * mix(0.095, 0.16, uDark) *
          (0.42 + body * 0.65);
        alpha += core * highlight * mix(0.20, 0.34, uDark);
        alpha += core * rim * mix(0.09, 0.14, uDark);
        alpha += core * caustic * mix(0.025, 0.055, uDark);
        alpha += halo * mix(0.006, 0.02, uDark);
        whitening = highlight * 0.38 * uDark;
      #elif PRESET == 9
        float breath = 0.86 + 0.14 *
          sin(t * 4.0 + uTime * 0.12 + u * 2.0);
        alpha = core * mix(0.18, 0.29, uDark) *
          mix(0.65, 1.45, depth) * breath;
        alpha += halo * mix(0.004, 0.016, uDark) *
          mix(0.65, 1.7, depth);
        whitening = depth * 0.08 * uDark;
      #elif PRESET == 10
        float frequency = 12.0 + floor(seed * 7.0);
        float phase = fract(
          t * frequency - uTime * (0.24 + seed * 0.13) + seed
        );
        float duty = 0.20 + seed * 0.16;
        float edgeAA = min(0.12, max(0.004, alongAA * frequency));
        float dash = smoothstep(0.0, edgeAA, phase) *
          (1.0 - smoothstep(duty - edgeAA, duty + edgeAA, phase));
        float leading = gaussian(phase - duty * 0.82, duty * 0.17);
        alpha = dash * (
          core * mix(0.28, 0.47, uDark) *
            (0.60 + phase / max(duty, 0.01) * 0.40) +
          halo * mix(0.006, 0.022, uDark)
        );
        whitening = dash * leading * 0.20 * uDark;
      #elif PRESET == 11
        float isActive = step(0.60, fract(seed * 13.71));
        float centre = fract(uTime * (0.014 + seed * 0.007) + seed);
        float arrival = smoothstep(0.0, 0.035, centre) *
          (1.0 - smoothstep(0.96, 1.0, centre));
        float presence = isActive * arrival;

        float headWidth = max(0.009, alongAA * 1.5);
        float head = gaussian(t - centre, headWidth);
        float behind = max(0.0, centre - t);
        float tail = exp(-behind / (0.060 + seed * 0.050)) *
          (1.0 - smoothstep(
            centre,
            centre + max(0.004, alongAA),
            t
          ));

        float dropletRadius = radius +
          head * (1.65 + seed * 0.85);
        float dropletCore = coverage(distance, dropletRadius, aa);
        float dropletHalo = gaussian(distance, dropletRadius + 1.9);
        float trailCore = gaussian(distance, 0.48 + tail * 0.48);
        float trailHalo = gaussian(distance, 2.1 + tail * 0.65);

        alpha = core * mix(0.10, 0.17, uDark);
        alpha += halo * mix(0.003, 0.007, uDark);
        alpha += presence * (
          tail * trailCore * mix(0.20, 0.37, uDark) +
          tail * trailHalo * mix(0.010, 0.027, uDark) +
          head * (
            dropletCore * mix(0.43, 0.75, uDark) +
            dropletHalo * mix(0.026, 0.078, uDark)
          )
        );

        whitening = presence * head * 0.45 * uDark;
        alpha *= 1.0 - 0.30 * smoothstep(0.88, 1.0, t);
      #endif

      vec3 outer = side < 0.0 ? uLeft : uRight;
      float colourProgress = smoothstep(
        0.06, 0.98,
        t + 0.045 * sin(t * 6.0 + seed * 4.0)
      );
      vec3 colour = mix(outer, uPink, colourProgress);
      colour = mix(
        colour,
        vec3(1.0, 0.78, 0.94),
        clamp(whitening, 0.0, 0.65)
      );
      colour *= brightness;

      alpha *= (0.72 + seed * 0.28) * (0.82 + 0.18 * t);

      vec2 ellipse = (
        vPosition.xy - uHeadline.xy
      ) / max(uHeadline.zw, vec2(1.0));
      float headlineFade = mix(
        0.055, 1.0,
        smoothstep(0.65, 1.20, length(ellipse))
      );
      alpha *= mix(1.0, headlineFade, uHasHeadline);

      // Preserve the old top-stage fade in top mode. Around mode only
      // fades at the section's bottom edge.
      float fadeStart = uAround < 0.5
        ? uHub.y + 3.0
        : uSize.y * 0.84;
      float fadeEnd = uAround < 0.5
        ? uHub.y + 40.0
        : uSize.y;

      alpha *= 1.0 - smoothstep(
        fadeStart,
        max(fadeStart + 1.0, fadeEnd),
        vPosition.y
      );

      alpha *= 1.0 - smoothstep(
        max(0.0, extent - 2.0), extent, distance
      );
      alpha = clamp(alpha, 0.0, 0.94);
      OUTPUT = vec4(colour * alpha, alpha);
    }
  `

  function compile(context: GL, type: number, source: string): WebGLShader {
    const shader = context.createShader(type)
    if (!shader) throw new Error('Shader allocation failed')

    context.shaderSource(shader, source)
    context.compileShader(shader)

    if (!context.getShaderParameter(shader, context.COMPILE_STATUS)) {
      const message = context.getShaderInfoLog(shader)
      context.deleteShader(shader)
      throw new Error(message || 'Shader compilation failed')
    }

    return shader
  }

  function releaseGL() {
    if (gl && !gl.isContextLost()) {
      if (vertexBuffer) gl.deleteBuffer(vertexBuffer)
      if (indexBuffer) gl.deleteBuffer(indexBuffer)
      if (program) gl.deleteProgram(program)
    }

    vertexBuffer = null
    indexBuffer = null
    program = null
    pathAttribute = -1
    threadCount = 0
    indexCount = 0
    batches = []
  }

  function createProgram() {
    if (!gl) return

    const context = gl
    const derivatives = webgl2 ||
      Boolean(context.getExtension('OES_standard_derivatives'))
    const precision = context.getShaderPrecisionFormat(
      context.FRAGMENT_SHADER,
      context.HIGH_FLOAT,
    )
    const fragmentPrecision = precision?.precision ? 'highp' : 'mediump'
    const presetDefine = `#define PRESET ${selected}\n`

    const vertexSource =
      (webgl2 ? '#version 300 es\n' : '') +
      presetDefine +
      vertexBody
        .replace(/ATTRIBUTE/g, webgl2 ? 'in' : 'attribute')
        .replace(/VARYING_OUT/g, webgl2 ? 'out' : 'varying')

    const fragmentPrefix = webgl2
      ? '#version 300 es\n'
      : derivatives
        ? '#extension GL_OES_standard_derivatives : enable\n'
        : ''

    const fragmentSource =
      fragmentPrefix +
      presetDefine +
      (derivatives ? '#define HAS_DERIVATIVES\n' : '') +
      fragmentBody
        .replace(/FRAGMENT_PRECISION/g, fragmentPrecision)
        .replace(/VARYING_IN/g, webgl2 ? 'in' : 'varying')
        .replace(
          'void main()',
          `${webgl2 ? 'out vec4 fragmentColour;\n' : ''}void main()`,
        )
        .replace(/OUTPUT/g, webgl2 ? 'fragmentColour' : 'gl_FragColor')

    let vertexShader: WebGLShader | null = null
    let fragmentShader: WebGLShader | null = null
    let nextProgram: WebGLProgram | null = null

    try {
      vertexShader = compile(context, context.VERTEX_SHADER, vertexSource)
      fragmentShader = compile(context, context.FRAGMENT_SHADER, fragmentSource)
      nextProgram = context.createProgram()
      if (!nextProgram) throw new Error('Program allocation failed')

      context.attachShader(nextProgram, vertexShader)
      context.attachShader(nextProgram, fragmentShader)
      context.linkProgram(nextProgram)

      if (!context.getProgramParameter(nextProgram, context.LINK_STATUS)) {
        throw new Error(context.getProgramInfoLog(nextProgram) || 'Program link failed')
      }

      program = nextProgram
      context.useProgram(program)
      pathAttribute = context.getAttribLocation(program, 'aPath')
      if (pathAttribute < 0) throw new Error('Path attribute unavailable')

      for (const name of [
        'uSize', 'uHub', 'uTime', 'uCount', 'uPixelRatio', 'uHeadline',
        'uHasHeadline', 'uDark', 'uLeft', 'uRight', 'uPink',
        'uAround', 'uStretch', 'uLowerLeft', 'uLowerRight',
      ]) {
        uniforms[name] = context.getUniformLocation(program, name)
      }

      vertexBuffer = context.createBuffer()
      indexBuffer = context.createBuffer()
      if (!vertexBuffer || !indexBuffer) {
        throw new Error('Buffer allocation failed')
      }

      context.disable(context.DEPTH_TEST)
      context.disable(context.CULL_FACE)
      context.enable(context.BLEND)
      context.clearColor(0, 0, 0, 0)
    } catch (error) {
      if (nextProgram && nextProgram !== program) {
        context.deleteProgram(nextProgram)
      }
      throw error
    } finally {
      if (vertexShader) context.deleteShader(vertexShader)
      if (fragmentShader) context.deleteShader(fragmentShader)
    }
  }

  function buildMesh(count: number) {
    if (!gl || !vertexBuffer || !indexBuffer || count === threadCount) return

    const verticesPerThread = (segments + 1) * 2
    const indicesPerThread = segments * 6
    const totalThreads = count * 2
    const threadsPerBatch = Math.floor(65536 / verticesPerThread)
    const vertices = new Float32Array(totalThreads * verticesPerThread * 4)
    const indices = new Uint16Array(totalThreads * indicesPerThread)
    const nextBatches: DrawBatch[] = []

    let vertexOffset = 0
    let indexOffset = 0

    // Each batch uses local 16-bit indices, including in WebGL 1.
    for (let first = 0; first < totalThreads; first += threadsPerBatch) {
      const batchThreads = Math.min(threadsPerBatch, totalThreads - first)
      const batch: DrawBatch = {
        vertexByteOffset: vertexOffset * Float32Array.BYTES_PER_ELEMENT,
        indexByteOffset: indexOffset * Uint16Array.BYTES_PER_ELEMENT,
        count: batchThreads * indicesPerThread,
      }

      let base = 0

      for (let local = 0; local < batchThreads; local++) {
        const absolute = first + local
        const side = absolute < count ? -1 : 1
        const thread = absolute % count
        const u = thread / Math.max(1, count - 1)

        for (let segment = 0; segment <= segments; segment++) {
          for (const edge of [-1, 1]) {
            vertices[vertexOffset++] = segment / segments
            vertices[vertexOffset++] = edge
            vertices[vertexOffset++] = u
            vertices[vertexOffset++] = side
          }
        }

        for (let segment = 0; segment < segments; segment++) {
          const a = base + segment * 2
          indices[indexOffset++] = a
          indices[indexOffset++] = a + 1
          indices[indexOffset++] = a + 2
          indices[indexOffset++] = a + 2
          indices[indexOffset++] = a + 1
          indices[indexOffset++] = a + 3
        }

        base += verticesPerThread
      }

      nextBatches.push(batch)
    }

    gl.bindBuffer(gl.ARRAY_BUFFER, vertexBuffer)
    gl.bufferData(gl.ARRAY_BUFFER, vertices, gl.STATIC_DRAW)
    gl.enableVertexAttribArray(pathAttribute)

    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, indexBuffer)
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, indices, gl.STATIC_DRAW)

    batches = nextBatches
    threadCount = count
    indexCount = indices.length
  }

  function updateUniforms() {
    if (!gl || !program || lost) return

    const colours = palette()
    gl.useProgram(program)
    gl.viewport(0, 0, surface.width, surface.height)
    gl.uniform2f(uniforms.uSize, width, height)
    gl.uniform2f(uniforms.uHub, hubX, hubY)
    gl.uniform2f(uniforms.uPixelRatio, pixelX, pixelY)
    gl.uniform4f(
      uniforms.uHeadline,
      headline.x, headline.y, headline.rx, headline.ry,
    )
    gl.uniform1f(uniforms.uCount, threadCount)
    gl.uniform1f(uniforms.uHasHeadline, headline.visible ? 1 : 0)
    gl.uniform1f(uniforms.uDark, dark ? 1 : 0)
    gl.uniform1f(uniforms.uAround, props.sources === 'around' ? 1 : 0)
    gl.uniform1f(uniforms.uStretch, STRETCH)
    gl.uniform3fv(uniforms.uLowerLeft, lowerLeft)
    gl.uniform3fv(uniforms.uLowerRight, lowerRight)
    gl.uniform3fv(uniforms.uLeft, colours.left)
    gl.uniform3fv(uniforms.uRight, colours.right)
    gl.uniform3fv(uniforms.uPink, colours.hub)

    gl.blendFunc(gl.ONE, dark ? gl.ONE : gl.ONE_MINUS_SRC_ALPHA)
  }

  function stop() {
    if (frame) cancelAnimationFrame(frame)
    frame = 0
    lastTime = 0
  }

  function requestFrame() {
    if (
      disposed || lost || document.hidden || frame ||
      !gl || !program || !indexCount
    ) return

    frame = requestAnimationFrame(tick)
  }

  function tick(now: number) {
    frame = 0
    if (disposed || lost || document.hidden || !gl || !program || !indexCount) {
      return
    }

    const context = gl

    if (context.isContextLost()) {
      lost = true
      stop()
      setLive(false)
      releaseGL()
      return
    }

    if (!motion.matches) {
      if (lastTime) elapsed += Math.min((now - lastTime) / 1000, 0.06)
      lastTime = now
    } else {
      lastTime = 0
    }

    try {
      context.useProgram(program)
      context.clear(context.COLOR_BUFFER_BIT)
      context.uniform1f(uniforms.uTime, motion.matches ? 0 : elapsed)
      context.bindBuffer(context.ARRAY_BUFFER, vertexBuffer)
      context.bindBuffer(context.ELEMENT_ARRAY_BUFFER, indexBuffer)
      context.enableVertexAttribArray(pathAttribute)

      for (const batch of batches) {
        context.vertexAttribPointer(
          pathAttribute,
          4,
          context.FLOAT,
          false,
          16,
          batch.vertexByteOffset,
        )
        context.drawElements(
          context.TRIANGLES,
          batch.count,
          context.UNSIGNED_SHORT,
          batch.indexByteOffset,
        )
      }

      if (context.isContextLost()) {
        lost = true
        stop()
        setLive(false)
        releaseGL()
        return
      }

      if (!live) {
        if (context.getError() !== context.NO_ERROR) {
          fallback()
          return
        }
        setLive(true)
      }
    } catch {
      fallback()
      return
    }

    if (!motion.matches) requestFrame()
  }

  function fallback() {
    stop()
    setLive(false)

    const contextWasLost = Boolean(gl?.isContextLost())
    releaseGL()
    lost = contextWasLost

    if (!contextWasLost) {
      gl = null
      surface.width = surface.width
    }
  }

  function contextLost(event: Event) {
    event.preventDefault()
    if (disposed) return

    lost = true
    stop()
    setLive(false)
    releaseGL()
  }

  function contextRestored() {
    if (disposed || !gl) return

    lost = false
    setLive(false)

    try {
      releaseGL()
      createProgram()
      layout()
    } catch {
      fallback()
    }
  }

  function lowerParameter(distance: number, span: number) {
    const sourceX = span + 28
    const firstX = sourceX + span * (STRETCH - 1) * 0.16
    const target = Math.max(1, Math.min(sourceX - 1, distance))

    let lo = 0
    let hi = 1

    // The relevant branch is the inward sweep after the offscreen start.
    for (let iteration = 0; iteration < 28; iteration++) {
      const t = (lo + hi) / 2
      const s = 1 - t
      const x = s * s * s * sourceX + 3 * s * s * t * firstX
      if (x > target) lo = t
      else hi = t
    }

    return Math.max(0.025, Math.min(0.97, (lo + hi) / 2))
  }

  function measureLowerGuides(
    elements: HTMLElement[],
    heroRect: DOMRect,
    scaleX: number,
    scaleY: number,
    hub: HTMLElement | null,
  ) {
    const depth = Math.max(1, height - hubY)
    const margin = 18 + Math.min(40, hubY * 0.12)

    for (const side of [-1, 1]) {
      const span = Math.max(1, side < 0 ? hubX : width - hubX)
      let nearest = span * 0.20
      let farthest = span * 0.72
      let floorY = hubY + Math.min(150, Math.max(60, depth * 0.34))
      let found = false

      for (const element of elements) {
        if (
          element === hub ||
          hub?.contains(element) ||
          element.contains(hub) ||
          element === surface
        ) continue

        const bounds = element.getBoundingClientRect()
        if (bounds.width < 8 || bounds.height < 8) continue

        const left = (bounds.left - heroRect.left) * scaleX - hero!.clientLeft
        const right = (bounds.right - heroRect.left) * scaleX - hero!.clientLeft
        const top = (bounds.top - heroRect.top) * scaleY - hero!.clientTop
        const bottom = (bounds.bottom - heroRect.top) * scaleY - hero!.clientTop

        if (bottom <= hubY + 16 || top >= height) continue

        // Broad wrappers describe empty space between their children.
        if (right - left > width * 0.90 && element.children.length > 1) {
          continue
        }

        const near = side < 0 ? hubX - right : left - hubX
        const far = side < 0 ? hubX - left : right - hubX

        if (far <= 12 || near >= span + 28) continue

        // Preserve the hub's central approach. Centred lower controls are
        // approached along their outside edge rather than their whole wrapper.
        const inner = Math.max(
          Math.min(span * 0.10, 36),
          near - margin,
        )
        const outer = Math.min(span + 12, far + margin)

        if (!found) {
          nearest = inner
          farthest = outer
          floorY = bottom + margin
          found = true
        } else {
          nearest = Math.min(nearest, inner)
          farthest = Math.max(farthest, outer)
          floorY = Math.max(floorY, bottom + margin)
        }
      }

      const guide = side < 0 ? lowerLeft : lowerRight
      guide[0] = lowerParameter(farthest, span)
      guide[1] = lowerParameter(nearest, span)
      guide[2] = floorY
    }
  }

  function layout() {
    layoutFrame = 0
    if (disposed) return

    const rect = hero!.getBoundingClientRect()
    width = Math.max(1, hero!.clientWidth || rect.width)
    const scaleX = rect.width > 0 ? width / rect.width : 1
    const scaleY = rect.height > 0 ? hero!.offsetHeight / rect.height : 1

    const hub = hero!.querySelector<HTMLElement>('.atlas-hub')
    const title = hero!.querySelector<HTMLElement>('h1')
    const clearanceElements = Array.from(
      hero!.querySelectorAll<HTMLElement>(clearanceSelector),
    )
    const targets = new Set<Element>([hero!, ...clearanceElements])
    if (hub) targets.add(hub)
    if (title) targets.add(title)

    for (const element of observed) {
      if (!targets.has(element)) {
        resizeObserver?.unobserve(element)
        observed.delete(element)
      }
    }

    for (const element of targets) {
      if (!observed.has(element)) {
        resizeObserver?.observe(element)
        observed.add(element)
      }
    }

    if (hub) {
      const hubRect = hub.getBoundingClientRect()
      hubX = (hubRect.left + hubRect.width / 2 - rect.left) *
        scaleX - hero!.clientLeft
      hubY = (hubRect.top + hubRect.height / 2 - rect.top) *
        scaleY - hero!.clientTop
    } else {
      hubX = width / 2
      hubY = width < 640 ? 360 : 310
    }

    hubX = Math.max(1, Math.min(width - 1, hubX))
    hubY = Math.max(1, hubY)
    height = Math.max(1, hero!.clientHeight || hubY + 40)

    headline.visible = Boolean(title)
    if (title) {
      const titleRect = title.getBoundingClientRect()
      headline.x = (titleRect.left + titleRect.width / 2 - rect.left) *
        scaleX - hero!.clientLeft
      headline.y = (titleRect.top + titleRect.height / 2 - rect.top) *
        scaleY - hero!.clientTop
      headline.rx = titleRect.width * scaleX * 0.56 + 24
      headline.ry = titleRect.height * scaleY * 0.85 + 25
    }

    measureLowerGuides(clearanceElements, rect, scaleX, scaleY, hub)

    const dpr = Math.min(2, window.devicePixelRatio || 1)
    const bufferWidth = Math.max(1, Math.round(width * dpr))
    const bufferHeight = Math.max(1, Math.round(height * dpr))

    surface.style.height = `${height}px`
    surface.dataset.threads = String(selected)
    surface.dataset.threadsName = presets[selected - 1].name
    surface.dataset.sources = props.sources

    if (surface.width !== bufferWidth) surface.width = bufferWidth
    if (surface.height !== bufferHeight) surface.height = bufferHeight

    pixelX = bufferWidth / width
    pixelY = bufferHeight / height

    if (gl && !lost) {
      try {
        buildMesh(requestedCount())
        updateUniforms()
      } catch {
        fallback()
        return
      }
    }

    requestFrame()
  }

  function scheduleLayout() {
    if (disposed || layoutFrame) return
    layoutFrame = requestAnimationFrame(layout)
  }

  function selectionChanged() {
    const next = resolveVariant()
    if (disposed || next === selected) return
    selected = next
    elapsed = 0
    stop()
    setLive(false)

    if (lost) return

    if (gl) {
      try {
        releaseGL()
        createProgram()
        layout()
      } catch {
        fallback()
      }
    } else {
      layout()
    }
  }

  function visibilityChanged() {
    if (document.hidden) stop()
    else requestFrame()
  }

  function motionChanged() {
    stop()
    requestFrame()
  }

  const resizeObserver = typeof ResizeObserver !== 'undefined'
    ? new ResizeObserver(scheduleLayout)
    : null
  const contentObserver = new MutationObserver(scheduleLayout)
  const themeObserver = new MutationObserver(() => {
    const nextDark = root.classList.contains('dark')
    if (dark === nextDark) return
    dark = nextDark

    try {
      updateUniforms()
      requestFrame()
    } catch {
      fallback()
    }
  })

  function watchDpr() {
    dprQuery?.removeEventListener('change', dprChanged)
    dprQuery = matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`)
    dprQuery.addEventListener('change', dprChanged)
  }

  function dprChanged() {
    watchDpr()
    scheduleLayout()
  }

  const unwatchVariant = watch(() => props.variant, selectionChanged)
  const unwatchGeometry = watch(
    () => [props.sources, props.density] as const,
    scheduleLayout,
  )

  surface.addEventListener('webglcontextlost', contextLost, false)
  surface.addEventListener('webglcontextrestored', contextRestored, false)
  document.addEventListener('visibilitychange', visibilityChanged)
  window.addEventListener('resize', scheduleLayout, { passive: true })
  window.addEventListener('popstate', selectionChanged)
  window.addEventListener('hashchange', selectionChanged)
  motion.addEventListener('change', motionChanged)

  themeObserver.observe(root, { attributes: true, attributeFilter: ['class'] })
  contentObserver.observe(hero, { childList: true, subtree: true })
  watchDpr()

  const attributes: WebGLContextAttributes = {
    alpha: true,
    antialias: true,
    premultipliedAlpha: true,
    depth: false,
    stencil: false,
    preserveDrawingBuffer: false,
    powerPreference: 'low-power',
  }

  try {
    gl = surface.getContext('webgl2', attributes)
  } catch {
    gl = null
  }
  webgl2 = Boolean(gl)

  if (!gl) {
    try {
      gl = surface.getContext('webgl', attributes)
    } catch {
      gl = null
    }
  }

  try {
    if (gl) {
      createProgram()
      layout()
    } else {
      fallback()
      layout()
    }
  } catch {
    fallback()
  }

  document.fonts?.ready.then(() => {
    if (!disposed) scheduleLayout()
  })
  document.fonts?.addEventListener('loadingdone', scheduleLayout)

  dispose = () => {
    disposed = true
    stop()
    setLive(false)
    if (layoutFrame) cancelAnimationFrame(layoutFrame)
    unwatchVariant()
    unwatchGeometry()

    resizeObserver?.disconnect()
    contentObserver.disconnect()
    themeObserver.disconnect()
    dprQuery?.removeEventListener('change', dprChanged)
    motion.removeEventListener('change', motionChanged)
    window.removeEventListener('resize', scheduleLayout)
    window.removeEventListener('popstate', selectionChanged)
    window.removeEventListener('hashchange', selectionChanged)
    document.removeEventListener('visibilitychange', visibilityChanged)
    document.fonts?.removeEventListener('loadingdone', scheduleLayout)
    surface.removeEventListener('webglcontextlost', contextLost)
    surface.removeEventListener('webglcontextrestored', contextRestored)
    releaseGL()

    if (changedPosition && hero.style.position === 'relative') {
      hero.style.position = previousPosition
    }
    if (hero.style.isolation === 'isolate') {
      hero.style.isolation = previousIsolation
    }
  }
})

onBeforeUnmount(() => dispose())
</script>

<style scoped>
.atlas-threads {
  position: absolute;
  top: 0;
  left: 0;
  z-index: -1;
  display: block;
  visibility: hidden;
  width: 100%;
  pointer-events: none;
  background: transparent;
}
</style>
