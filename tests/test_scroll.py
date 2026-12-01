from backend.editor import scroll

APP = """export default function App() {
  return (<><Hero /><FeaturedBreads /><Testimonials /><Contact /></>);
}"""
FILES = {
    "src/App.jsx": APP,
    "src/components/Hero.jsx": '<section id="hero" data-section="hero" data-vox-id="Hero"><h1>Fresh every morning</h1></section>',
    "src/components/FeaturedBreads.jsx": '<section id="breads" data-section="breads" data-vox-id="FeaturedBreads"><h2>Our sourdough and pav</h2></section>',
    "src/components/Testimonials.jsx": '<section id="testimonials" data-vox-id="Testimonials"><h2>What neighbours say</h2></section>',
    "src/components/Contact.jsx": '<section id="contact" data-vox-id="Contact"><h2>Visit us</h2></section>',
}


def found():
    return scroll.sections(FILES)


def test_sections_in_page_order_with_ids():
    secs = found()
    assert [s["name"] for s in secs] == ["Hero", "FeaturedBreads", "Testimonials", "Contact"]
    assert secs[1]["id"] == "breads"


def test_matches_names_synonyms_and_content():
    secs = found()
    assert scroll.match("the contact section", secs)["name"] == "Contact"
    assert scroll.match("reviews", secs)["name"] == "Testimonials"
    assert scroll.match("featured breads", secs)["name"] == "FeaturedBreads"
    assert scroll.match("the sourdough part", secs)["name"] == "FeaturedBreads"
    assert scroll.match("where to find the shop", secs)["name"] == "Contact"


def test_no_match_for_unknown():
    assert scroll.match("pricing table", found()) is None


def test_moves():
    assert scroll.move("next section") == "next"
    assert scroll.move("go back up") == "previous"
    assert scroll.move("the top") == "top"
    assert scroll.move("bottom of the page") == "bottom"
    assert scroll.move("menu") is None
