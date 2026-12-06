---
name: kb-diagram
description: >-
  Always consider a diagram when it clarifies architecture, flow, sequence, or
  a data model; pick the smallest useful type and emit self-contained SVG,
  Mermaid, or diagram-design fenced blocks with short labels.
---

# KB Diagram

A diagram is a communication tool, not decoration. Reach for one whenever a
reader would otherwise have to hold several relationships in their head.

## When to use one

Consider a diagram for:

- Architecture or module boundaries.
- Request, event, or data flow across components.
- Sequence of interactions between services or actors.
- State machines and lifecycle transitions.
- Data models, schemas, and relationships.
- Any explanation where "A calls B, B writes C" is the core point.

Skip the diagram when the content is a short list, a single function, or a
linear set of steps that prose already handles cleanly. A diagram that adds
no information is noise.

## Choose the smallest useful type

Pick the least complex form that answers the question:

| Need | Type |
| --- | --- |
| Components and connections | architecture / flowchart |
| Ordered interactions over time | sequence |
| States and transitions | state machine |
| Tables and relations | ER / data model |
| A few boxes and arrows | inline SVG |

Prefer fewer nodes; if a diagram needs a legend and a paragraph to explain it,
split it or drop it.

## Output formats

Emit exactly one fenced block in one of these forms.

Self-contained inline SVG (no external assets, no scripts):

```svg
<svg xmlns="http://www.w3.org/2000/svg" width="420" height="160" viewBox="0 0 420 160">
  <rect x="20" y="50" width="120" height="60" rx="8" fill="#eef" stroke="#446"/>
  <text x="80" y="85" text-anchor="middle" font-family="sans-serif" font-size="14">client</text>
  <rect x="280" y="50" width="120" height="60" rx="8" fill="#efe" stroke="#464"/>
  <text x="340" y="85" text-anchor="middle" font-family="sans-serif" font-size="14">service</text>
  <line x1="140" y1="80" x2="280" y2="80" stroke="#333" stroke-width="2"/>
  <polygon points="280,80 270,75 270,85" fill="#333"/>
</svg>
```

Mermaid for structured diagrams:

```mermaid
flowchart LR
  A[client] --> B[service]
  B --> C[(store)]
```

The `diagram-design` fence when the diagram needs the richer styled layout:

```diagram-design
title: Request path
nodes:
  - { id: client, label: client }
  - { id: service, label: service }
edges:
  - { from: client, to: service, label: request }
```

## Keep labels short

- One to three words per node; consistent naming with the code.
- Verbs on edges only when the direction is not obvious.
- No paragraphs inside boxes — explain in the prose around it.

Before shipping, confirm the diagram answers the question, renders in the
target viewer, and prose states the one takeaway to keep.
