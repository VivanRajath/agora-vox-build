// Vox Build motion kit: modern scroll and pointer motion on framer-motion. Fixed file: written by Vox Build.
//
//   import { Reveal, Stagger, Parallax, ParallaxImage, ScrollProgress, Magnetic, Tilt, Marquee, CountUp, StickyScroll } from "../kit/motion.jsx";
//
// Every helper respects prefers-reduced-motion (content shows, nothing moves) and is safe to render on the server.
import { Children, useEffect, useRef, useState } from "react";
import { animate, motion, useInView, useMotionValue, useReducedMotion, useScroll, useSpring, useTransform } from "framer-motion";

const EASE = [0.22, 1, 0.36, 1];

/** Fades and lifts its content in the first time it scrolls into view. */
export function Reveal({ children, delay = 0, y = 28, x = 0, className = "", as = "div", once = true }) {
  const reduce = useReducedMotion();
  const Tag = motion[as] || motion.div;
  return (
    <Tag
      className={className}
      initial={reduce ? false : { opacity: 0, y, x }}
      whileInView={{ opacity: 1, y: 0, x: 0 }}
      viewport={{ once, margin: "-10% 0px" }}
      transition={{ duration: 0.8, ease: EASE, delay }}
    >
      {children}
    </Tag>
  );
}

/** Reveals each child in turn (cards, list items, menu rows). */
export function Stagger({ children, gap = 0.08, y = 24, className = "", itemClassName = "", as = "div" }) {
  const Tag = as;
  return (
    <Tag className={className}>
      {Children.toArray(children).map((child, i) => (
        <Reveal key={i} delay={i * gap} y={y} className={itemClassName}>{child}</Reveal>
      ))}
    </Tag>
  );
}

/** One item of a <Stagger> written by hand (Stagger already wraps each child; this is the same reveal). */
export function StaggerItem({ children, delay = 0, className = "", as = "div" }) {
  return <Reveal delay={delay} className={className} as={as}>{children}</Reveal>;
}

/** Moves its content at a different speed from the page while scrolling (depth). speed: -1..1, 0.2 is subtle. */
export function Parallax({ children, speed = 0.2, className = "" }) {
  const ref = useRef(null);
  const reduce = useReducedMotion();
  const { scrollYProgress } = useScroll({ target: ref, offset: ["start end", "end start"] });
  const y = useTransform(scrollYProgress, [0, 1], [speed * 160, speed * -160]);
  return (
    <motion.div ref={ref} className={className} style={reduce ? undefined : { y }}>
      {children}
    </motion.div>
  );
}

/** An image that drifts inside its frame while scrolling. */
export function ParallaxImage({ src, alt = "", speed = 0.15, className = "", imgClassName = "" }) {
  const ref = useRef(null);
  const reduce = useReducedMotion();
  const { scrollYProgress } = useScroll({ target: ref, offset: ["start end", "end start"] });
  const y = useTransform(scrollYProgress, [0, 1], [`${-speed * 100}%`, `${speed * 100}%`]);
  return (
    <div ref={ref} className={`relative overflow-hidden ${className}`}>
      <motion.img
        src={src}
        alt={alt}
        loading="lazy"
        className={`absolute inset-0 h-full w-full object-cover ${imgClassName}`}
        style={reduce ? undefined : { y, scale: 1 + speed * 2 }}
      />
    </div>
  );
}

/** A thin bar across the top of the window that fills as the page is read. */
export function ScrollProgress({ className = "", color = "var(--color-accent, currentColor)" }) {
  const { scrollYProgress } = useScroll();
  const scaleX = useSpring(scrollYProgress, { stiffness: 120, damping: 30, restDelta: 0.001 });
  return (
    <motion.div
      aria-hidden="true"
      className={`fixed inset-x-0 top-0 z-50 h-1 origin-left ${className}`}
      style={{ scaleX, background: color }}
    />
  );
}

/** Pulls its content (a button, a logo) gently toward the pointer. */
export function Magnetic({ children, strength = 0.3, className = "" }) {
  const reduce = useReducedMotion();
  const x = useSpring(useMotionValue(0), { stiffness: 200, damping: 15 });
  const y = useSpring(useMotionValue(0), { stiffness: 200, damping: 15 });
  const move = (e) => {
    if (reduce) return;
    const r = e.currentTarget.getBoundingClientRect();
    x.set((e.clientX - r.left - r.width / 2) * strength);
    y.set((e.clientY - r.top - r.height / 2) * strength);
  };
  const leave = () => { x.set(0); y.set(0); };
  return (
    <motion.div className={`inline-block ${className}`} style={{ x, y }} onPointerMove={move} onPointerLeave={leave}>
      {children}
    </motion.div>
  );
}

/** Tilts a card in 3D toward the pointer (product cards, team photos, pricing). */
export function Tilt({ children, max = 10, className = "" }) {
  const reduce = useReducedMotion();
  const rx = useSpring(useMotionValue(0), { stiffness: 150, damping: 15 });
  const ry = useSpring(useMotionValue(0), { stiffness: 150, damping: 15 });
  const move = (e) => {
    if (reduce) return;
    const r = e.currentTarget.getBoundingClientRect();
    ry.set(((e.clientX - r.left) / r.width - 0.5) * 2 * max);
    rx.set(((e.clientY - r.top) / r.height - 0.5) * -2 * max);
  };
  const leave = () => { rx.set(0); ry.set(0); };
  return (
    <div style={{ perspective: 900 }} className={className}>
      <motion.div style={{ rotateX: rx, rotateY: ry, transformStyle: "preserve-3d" }} onPointerMove={move} onPointerLeave={leave} className="h-full">
        {children}
      </motion.div>
    </div>
  );
}

/** An endless horizontal strip (logos, keywords, dishes). */
export function Marquee({ children, speed = 30, className = "", reverse = false }) {
  const reduce = useReducedMotion();
  return (
    <div className={`overflow-hidden ${className}`}>
      <motion.div
        className="flex w-max gap-12"
        animate={reduce ? undefined : { x: reverse ? ["-50%", "0%"] : ["0%", "-50%"] }}
        transition={{ duration: speed, ease: "linear", repeat: Infinity }}
      >
        {children}
        <div aria-hidden="true" className="flex gap-12">{children}</div>
      </motion.div>
    </div>
  );
}

/** Counts up to a number when it scrolls into view (stats, years, customers). */
export function CountUp({ to, duration = 1.6, prefix = "", suffix = "", decimals = 0, className = "" }) {
  const ref = useRef(null);
  const inView = useInView(ref, { once: true, margin: "-10% 0px" });
  const reduce = useReducedMotion();
  const [value, setValue] = useState(reduce ? to : 0);
  useEffect(() => {
    if (!inView || reduce) return undefined;
    const controls = animate(0, to, { duration, ease: EASE, onUpdate: setValue });
    return () => controls.stop();
  }, [inView, reduce, to, duration]);
  return <span ref={ref} className={className}>{prefix}{Number(value).toFixed(decimals)}{suffix}</span>;
}

/** A section that stays on screen while the page scrolls past it; children(progress) gets a 0..1 MotionValue. */
export function StickyScroll({ children, height = "250vh", className = "" }) {
  const ref = useRef(null);
  const { scrollYProgress } = useScroll({ target: ref, offset: ["start start", "end end"] });
  return (
    <section ref={ref} style={{ height }} className={`relative ${className}`}>
      <div className="sticky top-0 h-screen overflow-hidden">
        {typeof children === "function" ? children(scrollYProgress) : children}
      </div>
    </section>
  );
}
