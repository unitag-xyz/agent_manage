'use strict'

// Animated decorative cover with a Canvas fallback; no network requests.
;(() => {
  const vertexSource = `
  attribute vec2 a_position;
  varying vec2 v_uv;
  void main() {
    v_uv = a_position * 0.5 + 0.5;
    gl_Position = vec4(a_position, 0.0, 1.0);
  }`

  const fragmentSource = `
  precision highp float;
  varying vec2 v_uv;
  uniform vec2 u_resolution;
  uniform vec2 u_pointer;
  uniform float u_time;

  float hash(vec2 p) {
    return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453);
  }
  float noise(vec2 p) {
    vec2 i = floor(p), f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    return mix(mix(hash(i), hash(i + vec2(1, 0)), f.x),
               mix(hash(i + vec2(0, 1)), hash(i + vec2(1, 1)), f.x), f.y);
  }
  float flow(vec2 p) {
    return noise(p) * 0.57 + noise(p * 2.03 + 8.0) * 0.28
      + noise(p * 4.01 - 3.0) * 0.15;
  }

  vec3 ribbon(vec2 uv, float index) {
    float t = u_time * 0.22;
    float x = uv.x * 5.4 + index * 1.7;
    float phase = t * (0.75 + index * 0.16);
    float center = 0.41 + sin(x * 0.83 + phase) * 0.15
      + sin(x * 1.72 - phase * 0.68 + index) * 0.065
      + (index - 1.0) * 0.065;
    center += u_pointer.y * 0.025 + u_pointer.x * (uv.x - 0.5) * 0.05;
    float fold = sin(x * 1.12 - phase * 0.6 + index * 0.8);
    float width = 0.035 + 0.15 * (0.5 + 0.5 * fold);
    float distance = uv.y - center;
    float s = distance / width;
    float mask = 1.0 - smoothstep(0.90, 1.03, abs(s));
    float turbulence = flow(vec2(x * 0.72 - t * 0.5, s * 0.6 + index));
    float silk = pow(0.5 + 0.5 * sin(s * 105.0 + turbulence * 9.0 + x * 1.7), 16.0);
    float highlight = pow(max(0.0, cos(s * 1.65 + fold * 1.4 + turbulence * 0.7)), 7.0);
    float edgeDistance = abs(abs(distance) - width * 0.93);
    float edge = exp(-edgeDistance * u_resolution.y * 0.9);
    float bloom = exp(-edgeDistance * 48.0);
    float lighting = 0.24 + pow(0.5 + 0.5 * sin(x * 1.5 + t * 0.8 + index), 3.0);
    vec3 bronze = vec3(0.30, 0.15, 0.045);
    vec3 champagne = vec3(1.0, 0.78, 0.43);
    vec3 ivory = vec3(1.0, 0.92, 0.70);
    vec3 body = mix(bronze, champagne, highlight) * (0.18 + highlight * 0.95 + silk * 0.13);
    vec3 result = body * mask * lighting;
    result += (ivory * edge * 0.7 + champagne * bloom * 0.13) * lighting;

    // Traveling energy glints follow the ribbon's folded edge, not straight screen lines.
    float head = mod(u_time * (0.037 + index * 0.008) + index * 0.39, 1.5) - 0.25;
    float along = uv.x - head;
    float trail = exp(-abs(along) * 26.0) * (1.0 - smoothstep(-0.01, 0.025, along));
    result += ivory * trail * (edge * 1.5 + bloom * 0.22);
    vec2 glintDelta = vec2(along * u_resolution.x / u_resolution.y, distance + width * 0.93);
    float glint = exp(-length(glintDelta) * 75.0);
    result += ivory * glint * 1.6;
    return result;
  }

  vec3 dust(vec2 uv, float layer) {
    vec2 drift = vec2(u_time * (0.018 + layer * 0.009), sin(u_time * 0.11 + layer) * 0.03);
    vec2 grid = (uv + drift + u_pointer * (0.008 + layer * 0.007)) * vec2(38.0, 12.0);
    vec2 cell = floor(grid);
    vec2 local = fract(grid) - 0.5;
    float seed = hash(cell + layer * 81.0);
    local -= vec2(hash(cell + 12.0), hash(cell - 5.0)) * 0.55 - 0.275;
    local.x *= u_resolution.x / u_resolution.y * 12.0 / 38.0;
    float radius = length(local);
    float point = exp(-radius * (65.0 - layer * 10.0));
    float halo = exp(-radius * 12.0) * 0.06;
    float alive = smoothstep(0.86, 1.0, seed);
    float shimmer = 0.45 + 0.55 * sin(u_time * 0.7 + seed * 40.0) * sin(u_time * 0.7 + seed * 40.0);
    return vec3(1.0, 0.77, 0.41) * (point + halo) * alive * shimmer * (0.5 + layer * 0.6);
  }

  void main() {
    vec2 uv = vec2(v_uv.x, 1.0 - v_uv.y);
    vec2 parallax = vec2(u_pointer.x * 0.016, u_pointer.y * 0.012);
    vec2 p = uv + parallax;
    vec3 color = vec3(0.018, 0.017, 0.019);
    float atmosphere = flow(vec2(p.x * 3.8 - u_time * 0.035, p.y * 2.3 + u_time * 0.02));
    float sideLight = exp(-length((p - vec2(0.16, 0.25)) * vec2(1.3, 2.4)) * 3.0)
      + exp(-length((p - vec2(0.87, 0.3)) * vec2(1.3, 2.4)) * 3.0);
    color += vec3(0.24, 0.13, 0.045) * atmosphere * sideLight * 0.65;
    color += ribbon(p, 0.0) * 0.65;
    color += ribbon(p, 1.0);
    color += ribbon(p, 2.0) * 0.8;
    color += dust(uv, 0.0) + dust(uv, 1.0);
    // Keep the bottom clean for the merchant avatar; softly feather the outer edges.
    color *= (1.0 - smoothstep(0.63, 0.98, uv.y));
    color *= 0.65 + 0.35 * sin(clamp(uv.x, 0.0, 1.0) * 3.14159);
    color = 1.0 - exp(-color * 1.3);
    color += vec3(0.025, 0.026, 0.029);
    gl_FragColor = vec4(color, 1.0);
  }`

  /** One draw call per frame. Null means the caller should use its Canvas 2D fallback. */
  function createGoldCoverRenderer(canvas                   ) {
    const gl = canvas.getContext('webgl', {
      alpha: false,
      antialias: false,
      depth: false,
      stencil: false,
      powerPreference: 'low-power',
      preserveDrawingBuffer: false,
    })
    if (!gl) return null
    const shaders                = []
    const program = gl.createProgram()
    const buffer = gl.createBuffer()
    const dispose = () => {
      shaders.forEach((shader) => gl.deleteShader(shader))
      gl.deleteProgram(program)
      gl.deleteBuffer(buffer)
    }
    if (!program || !buffer) {
      dispose()
      return null
    }
    for (const [type, source] of [
      [gl.VERTEX_SHADER, vertexSource],
      [gl.FRAGMENT_SHADER, fragmentSource],
    ]         ) {
      const shader = gl.createShader(type)
      if (!shader) {
        dispose()
        return null
      }
      shaders.push(shader)
      gl.shaderSource(shader, source)
      gl.compileShader(shader)
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
        dispose()
        return null
      }
      gl.attachShader(program, shader)
    }
    gl.linkProgram(program)
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
      dispose()
      return null
    }
    gl.useProgram(program)
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer)
    gl.bufferData(
      gl.ARRAY_BUFFER,
      new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]),
      gl.STATIC_DRAW,
    )
    const position = gl.getAttribLocation(program, 'a_position')
    gl.enableVertexAttribArray(position)
    gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0)
    const resolution = gl.getUniformLocation(program, 'u_resolution')
    const clock = gl.getUniformLocation(program, 'u_time')
    const pointer = gl.getUniformLocation(program, 'u_pointer')
    return {
      draw(time        , x        , y        ) {
        gl.viewport(0, 0, canvas.width, canvas.height)
        gl.uniform2f(resolution, canvas.width, canvas.height)
        gl.uniform1f(clock, time)
        gl.uniform2f(pointer, x, y)
        gl.drawArrays(gl.TRIANGLES, 0, 6)
      },
      dispose,
    }
  }

  function mountCover() {
    let canvas = document.querySelector('.shop-cover-canvas')
    const host = canvas?.parentElement
    if (!canvas || !host) return
    let renderer = createGoldCoverRenderer(canvas)
    let ctx = renderer ? null : canvas.getContext('2d', { alpha: false })
    if (!renderer && !ctx) {
      // A failed WebGL shader setup can leave the original canvas bound to WebGL.
      const fallback = canvas.cloneNode()
      ctx = fallback.getContext('2d', { alpha: false })
      if (!ctx) return
      canvas.replaceWith(fallback)
      canvas = fallback
    }
    canvas.dataset.renderer = renderer ? 'webgl' : 'canvas2d'

    const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
    let width = 1
    let height = 1
    let frame = 0
    let lastTime = 0
    let time = 0
    let visible = true
    let pointer = 0
    let pointerY = 0
    let drift = 0
    let driftY = 0
    let contextLost = false
    const canAnimate = () =>
      !contextLost && visible && !document.hidden && !motion.matches

    function draw() {
      if (contextLost) return
      drift += (pointer - drift) * 0.035
      driftY += (pointerY - driftY) * 0.035
      if (renderer) {
        renderer.draw(time, drift, driftY)
        return
      }
      if (!ctx) return
      ctx.globalCompositeOperation = 'source-over'
      ctx.fillStyle = '#0b0b0c'
      ctx.fillRect(0, 0, width, height)

      // A slow, asymmetrical atmosphere behind the ribbons; no central emblem.
      for (const side of [0.15, 0.85]) {
        const glow = ctx.createRadialGradient(
          width * side,
          height * 0.35,
          0,
          width * side,
          height * 0.35,
          width * 0.42,
        )
        glow.addColorStop(0, 'rgba(161,112,47,0.13)')
        glow.addColorStop(1, 'rgba(11,11,12,0)')
        ctx.fillStyle = glow
        ctx.fillRect(0, 0, width, height)
      }

      ctx.globalCompositeOperation = 'screen'
      const strands = width < 640 ? 16 : 28
      const steps = width < 640 ? 70 : 130
      for (let ribbon = 0; ribbon < 3; ribbon++) {
        const phase = time * (0.22 + ribbon * 0.045) + ribbon * 2.1
        const ribbonY = (u        , offset        ) => {
          const envelope = 0.3 + 0.7 * Math.pow(Math.abs(u - 0.5) * 2, 0.8)
          const wave =
            Math.sin(u * Math.PI * 2 + phase) * 0.17 +
            Math.sin(u * Math.PI * 3.2 - phase * 0.7) * 0.055
          const twist = Math.sin(u * Math.PI * 2 - phase * 0.5 + ribbon)
          return (
            height *
            (0.39 +
              ribbon * 0.065 +
              wave * envelope +
              offset * (0.1 + 0.2 * envelope) * twist +
              drift * (u - 0.5) * 0.09)
          )
        }
        for (let strand = 0; strand < strands; strand++) {
          const offset = strand / (strands - 1) - 0.5
          const edge = strand === 0 || strand === strands - 1
          const gradient = ctx.createLinearGradient(0, 0, width, 0)
          const alpha = edge ? 0.85 : 0.13 + 0.1 * Math.cos(offset * Math.PI)
          gradient.addColorStop(0, `rgba(174,120,47,${alpha * 0.5})`)
          gradient.addColorStop(0.24, `rgba(255,224,159,${alpha})`)
          gradient.addColorStop(0.53, `rgba(203,163,94,${alpha * 0.4})`)
          gradient.addColorStop(0.82, `rgba(255,232,185,${alpha})`)
          gradient.addColorStop(1, `rgba(169,116,50,${alpha * 0.55})`)
          ctx.strokeStyle = gradient
          ctx.lineWidth = edge ? 1.25 : 0.65
          ctx.beginPath()
          for (let step = 0; step <= steps; step++) {
            const u = step / steps
            const y = ribbonY(u, offset)
            if (step === 0) ctx.moveTo(u * width, y)
            else ctx.lineTo(u * width, y)
          }
          ctx.stroke()
        }
        // A single soft highlight runs along each ribbon, leaving a short luminous trail.
        const head = ((time * 0.055 + ribbon * 0.37 + 0.2) % 1.3) - 0.15
        const x = head * width
        const y = ribbonY(head, -0.5)
        const tail = ctx.createLinearGradient(x - width * 0.09, 0, x, 0)
        tail.addColorStop(0, 'rgba(255,222,158,0)')
        tail.addColorStop(1, 'rgba(255,236,197,0.9)')
        ctx.strokeStyle = tail
        ctx.lineWidth = 1.6
        ctx.beginPath()
        for (let step = 0; step <= 18; step++) {
          const u = head - 0.09 + (step / 18) * 0.09
          if (!step) ctx.moveTo(u * width, ribbonY(u, -0.5))
          else ctx.lineTo(u * width, ribbonY(u, -0.5))
        }
        ctx.stroke()
        const glint = ctx.createRadialGradient(x, y, 0, x, y, 18)
        glint.addColorStop(0, 'rgba(255,238,204,0.7)')
        glint.addColorStop(0.16, 'rgba(239,191,104,0.2)')
        glint.addColorStop(1, 'rgba(221,180,100,0)')
        ctx.fillStyle = glint
        ctx.fillRect(x - 18, y - 18, 36, 36)
      }

      // Deterministic sparse motes; warm glints travel without flashing.
      const count = width < 640 ? 18 : 42
      for (let index = 0; index < count; index++) {
        const seed = index * 2.399963
        const x = ((index * 0.618034 + time * (0.005 + (index % 3) * 0.001)) % 1) * width
        const y =
          height * (0.15 + (Math.sin(seed) * 0.5 + 0.5) * 0.48 + Math.sin(time * 0.3 + seed) * 0.03)
        const alpha = 0.13 + (Math.sin(time * 0.65 + seed) * 0.5 + 0.5) * 0.35
        ctx.fillStyle = `rgba(245,214,158,${alpha})`
        ctx.beginPath()
        ctx.arc(x, y, index % 7 === 0 ? 1.4 : 0.65, 0, Math.PI * 2)
        ctx.fill()
      }
      ctx.globalCompositeOperation = 'source-over'
    }

    function tick(now        ) {
      frame = 0
      if (!canAnimate()) return
      if (!lastTime || now - lastTime >= 1000 / 30) {
        time += lastTime ? Math.min((now - lastTime) / 1000, 0.1) : 0
        lastTime = now
        draw()
      }
      frame = requestAnimationFrame(tick)
    }
    function sync() {
      cancelAnimationFrame(frame)
      frame = 0
      lastTime = 0
      draw()
      if (canAnimate()) frame = requestAnimationFrame(tick)
    }
    function resize() {
      if (!canvas || !host) return
      width = Math.max(1, host.clientWidth)
      height = Math.max(1, host.clientHeight)
      const dpr = Math.min(window.devicePixelRatio || 1, 1.5)
      canvas.width = Math.round(width * dpr)
      canvas.height = Math.round(height * dpr)
      ctx?.setTransform(dpr, 0, 0, dpr, 0, 0)
      sync()
    }
    function move(event              ) {
      if (event.pointerType !== 'mouse' || motion.matches || !host) return
      const rect = host.getBoundingClientRect()
      pointer = ((event.clientX - rect.left) / rect.width - 0.5) * 2
      pointerY = ((event.clientY - rect.top) / rect.height - 0.5) * 2
    }
    function leave() {
      pointer = 0
      pointerY = 0
    }
    function lost(event       ) {
      event.preventDefault()
      contextLost = true
      sync()
    }
    function restored() {
      if (!canvas) return
      renderer?.dispose()
      renderer = createGoldCoverRenderer(canvas)
      contextLost = !renderer
      sync()
    }

    const resizeObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(resize) : null
    const intersectionObserver = typeof IntersectionObserver === 'function' ? new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting
      sync()
    }) : null
    if (resizeObserver) resizeObserver.observe(host)
    else window.addEventListener('resize', resize)
    intersectionObserver?.observe(host)
    motion.addEventListener('change', sync)
    document.addEventListener('visibilitychange', sync)
    host.addEventListener('pointermove', move, { passive: true })
    host.addEventListener('pointerleave', leave)
    canvas.addEventListener('webglcontextlost', lost)
    canvas.addEventListener('webglcontextrestored', restored)
    resize()
  }

  mountCover()
})()
