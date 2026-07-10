from app.services.quality_filters import QualityIssue, check_listing_quality


class TestMissingImages:
    def test_no_images_flagged(self):
        result = check_listing_quality(image_urls=[], title="A great product for everyone", bullet_points=["a", "b", "c"])
        assert QualityIssue.MISSING_IMAGES in result.issues
        assert not result.passed

    def test_blank_image_urls_flagged(self):
        result = check_listing_quality(
            image_urls=["", "   "], title="A great product for everyone", bullet_points=["a", "b", "c"]
        )
        assert QualityIssue.MISSING_IMAGES in result.issues

    def test_valid_image_passes(self):
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="A great product for everyone",
            bullet_points=["a", "b", "c"],
        )
        assert QualityIssue.MISSING_IMAGES not in result.issues


class TestTrademarkedKeywords:
    def test_trademarked_keyword_in_title_flagged(self):
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="Nike Running Shoes Replica",
            bullet_points=["a", "b", "c"],
        )
        assert QualityIssue.TRADEMARKED_KEYWORD in result.issues
        assert result.matched_keyword == "nike"
        assert not result.passed

    def test_trademarked_keyword_in_bullets_flagged(self):
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="Wireless Charger",
            bullet_points=["Compatible with iPhone", "Fast charging", "Durable"],
        )
        assert QualityIssue.TRADEMARKED_KEYWORD in result.issues

    def test_clean_listing_passes(self):
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="Universal Wireless Charging Pad",
            bullet_points=["Fast charging", "Compact design", "Wide compatibility"],
        )
        assert result.passed
        assert result.issues == ()
        assert result.matched_keyword is None

    def test_custom_keyword_set_respected(self):
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="Totally Generic Gadget",
            bullet_points=["a", "b", "c"],
            trademarked_keywords=frozenset({"generic"}),
        )
        assert QualityIssue.TRADEMARKED_KEYWORD in result.issues
        assert result.matched_keyword == "generic"

    def test_keyword_does_not_false_positive_inside_unrelated_word(self):
        """Regression: 'apple' must not match inside 'pineapple' -- substring containment was the original (buggy) implementation."""
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="Automatic Pineapple Corer and Slicer",
            bullet_points=["Stainless steel blade", "Easy to clean", "Compact storage"],
        )
        assert result.passed
        assert QualityIssue.TRADEMARKED_KEYWORD not in result.issues

    def test_multi_word_keyword_still_matches_as_whole_phrase(self):
        result = check_listing_quality(
            image_urls=["https://cdn.example.com/a.jpg"],
            title="Louis Vuitton Style Handbag",
            bullet_points=["a", "b", "c"],
        )
        assert QualityIssue.TRADEMARKED_KEYWORD in result.issues
        assert result.matched_keyword == "louis vuitton"


def test_both_issues_can_coexist():
    result = check_listing_quality(image_urls=[], title="Nike Air Max", bullet_points=["a", "b", "c"])
    assert set(result.issues) == {QualityIssue.MISSING_IMAGES, QualityIssue.TRADEMARKED_KEYWORD}
