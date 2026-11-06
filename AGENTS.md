# Frontend Development — Performance First

## Core Principle

**Smoothness and responsiveness are non-negotiable.**

The interface must feel immediate, fluid, and predictable. Visual beauty must never come at the cost of interaction performance.

Priority order:

1. Correctness and accessibility
2. Interaction responsiveness
3. Smooth scrolling and animations
4. Visual polish and decorative effects

## Rules

**1. Interaction First**
- Every user action should receive immediate visual feedback.
- Never delay interactions just to finish an animation.
- Animations must be interruptible and reversible.
- Prefer optimistic UI where appropriate.

**2. Animation Performance**
- Target 60 FPS or the display's native refresh rate where practical.
- Prefer `transform` and `opacity` for animations.
- Avoid animating layout properties such as `width`, `height`, `top`, `left`, and `margin` when cheaper alternatives exist.
- Avoid expensive animated shadows, large blur effects, and unnecessary filters.
- Never use `transition: all`.
- Use `will-change` sparingly and only when justified by profiling.

**3. Motion Discipline**
- Every animation must serve a purpose: feedback, spatial continuity, or communicating state changes.
- Avoid decorative animations on frequently used controls.
- Prefer short, subtle transitions.
- Do not animate keyboard navigation or focus changes in ways that delay usability.
- Respect `prefers-reduced-motion`.

**4. Rendering Performance**
- Avoid unnecessary React re-renders.
- Keep frequently changing animation values outside React state when appropriate.
- Avoid blocking the main thread with heavy computations.
- Pause expensive offscreen animations and rendering loops.
- Clean up event listeners, timers, observers, and animation frames.

**5. Performance Verification**
- Test scrolling, navigation, typing, dragging, and opening/closing interactive components.
- Use browser performance profiling when available.
- Investigate dropped frames, long tasks, and forced synchronous layouts.
- Aim for good Core Web Vitals, including INP ≤ 200ms at the 75th percentile.
- Test on mobile and less powerful devices when possible.

## Final Rule

**If an animation looks beautiful but makes the interface feel slower, simplify it or remove it.**

Never claim an interface is smooth solely because the code looks optimized. Verify its behavior in the browser.