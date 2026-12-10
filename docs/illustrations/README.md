# Editing the README diagrams

The SVGs are the source files. Edit a label or path directly and reload the project README to see it in context.

- [Review workflow](review-flight.svg) keeps the stages in four named groups (`push`, `read`, `checks`, and `report`). The dashed boundary encloses the steps that run in isolation. The arrows carry a signal in review order. When another Compassion service gains checks, update the example under **How a review runs** in the project README.
- [Review team](review-team.svg) gives each role a labeled node. The four face designs are in `<defs>` as `dove-face`, `owl-face`, `raven-face`, and `falcon-face`. Edit a face there to change the portrait inside its node. Each specialist’s connector also carries the animated request and return signal.

Colors, typography, and motion are in the style block at the top of each file. Check changes at phone width, in light and dark mode, and with reduced motion enabled. When a role or step changes, update the SVG description and the image’s alt text in the project README.
