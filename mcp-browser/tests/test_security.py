import pytest
from mcp_browser.security import BrowserSecurityError, safe_filename, validate_url

def test_allows_public_http_url_without_dns_for_ip():
    assert validate_url("https://8.8.8.8/") == "https://8.8.8.8/"

@pytest.mark.parametrize("url",["file:///etc/passwd","javascript:alert(1)","http://127.0.0.1/","http://10.0.0.1/","http://169.254.169.254/latest/meta-data/"])
def test_blocks_non_http_and_private_destinations(url):
    with pytest.raises(BrowserSecurityError): validate_url(url)

def test_blocks_embedded_credentials():
    with pytest.raises(BrowserSecurityError): validate_url("https://user:pass@example.com")

def test_sanitizes_download_filename():
    assert safe_filename("../hello world.pdf")=="helloworld.pdf"
    with pytest.raises(BrowserSecurityError): safe_filename("../")
