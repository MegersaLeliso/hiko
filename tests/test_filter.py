import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from filter import check_text  # noqa: E402

T = "Software Engineering Intern"

PASS = [
    "Pursuing a BS, MS, or PhD in Computer Science or related field.",
    "We are an equal opportunity employer. Applicants are considered without regard to race, U.S. citizenship status, or national origin.",
    "Must be authorized to work in the United States. CPT and OPT candidates welcome.",
    "Open to freshmen, sophomores, juniors and seniors.",
    "Priority given to rising seniors.",
    "Summer 2027 internship (May–August 2027).",
    "Will be enrolled full time in Fall 2027 at an accredited undergraduate program.",
    "Work closely with senior engineers and junior developers.",
    "Expected graduation in 2029 or later.",
    "Graduating between December 2027 and May 2031.",
    "Visa sponsorship is available for this role.",
    "No prior internship needed.",
    "Prior internship experience is not required.",
    "0-2 years of experience with JavaScript.",
    "1+ years of experience with Java through coursework or personal projects.",
    "Prior internship experience is a plus.",
    "Requires less than 1 year of related experience.",
    "Pursuing a Bachelor's in CS.\nOR currently pursuing Master’s Degree in Computer Science.",
    "Anticipated graduation date within one year of internship.",
    "1+ years of academic experience with programming languages such as C, C++, Python.",
    "1 plus year of software development experience with JavaScript; internships and substantial academic projects count.",
    "Experience with Node.js and Express preferred.",
    "Applications for the Summer 2027 program close in Spring 2027.",
    "We offer paid and unpaid leave as part of our benefits.",
    "This role is based in our Chicago office; must be eligible to work in the US.",
]
FAIL = {
    "Must be a U.S. citizen.": "Citizenship",
    "This role requires an active Secret clearance.": "Clearance",
    "We will not sponsor visas for this position now or in the future.": "sponsorship",
    "Must be authorized to work in the US without sponsorship now or in the future.": "sponsorship",
    "Candidates must be rising juniors or seniors in college.": "Junior/Senior",
    "Expected graduation date between December 2027 and June 2028.": "Class of 2027/2028",
    "Currently pursuing a PhD in Computer Science.": "graduate",
    "We are unable to accept CPT/OPT candidates for this program.": "CPT",
    "Data Science Intern - Summer 2027 (U.S. Person Required)": "U.S. Person",
    "Software Intern (US Citizenship Required)": "Citizenship",
    "2+ years of professional software development experience.": "2+ years",
    "Minimum of 1 year of industry experience required.": "1+ years",
    "Candidates must have completed at least one prior internship in software engineering.": "prior internship",
    "Previous internship experience is required.": "prior internship",
    "Course work in Computer Science or related field and 1 - 5 years work experience.": "1+ years",
    "This is an unpaid internship for high-school and college students.": "Unpaid",
    "The clearance required for this position is granted by the U.S. federal government and only U.S. citizens are eligible.": "Citizenship",
    "The position is based in the Netherlands (Amsterdam office).": "Not US",
    "Candidates must have the right to work in the EU.": "Not US",
}


def test_grad_text():
    from filter import check_text
    assert check_text("Candidates must be graduating between December 2027 and June 2028.")
    assert check_text("Open to students graduating in 2027 or 2028.")
    assert check_text("Must be graduating in 2029 or 2030.") is None
    assert check_text("Spring 2027 graduates are not eligible for our summer program.") is None
    assert check_text("Students graduating in 2027 / 2028; underclassmen are also encouraged to apply.") is None
    assert check_text("Open to all class years graduating 2027-2028 and beyond.") is None


def test_grad_tag():
    from filter import check_grad_tag
    assert check_grad_tag("2027-December / 2028-May")
    assert check_grad_tag("2028")
    assert check_grad_tag("2027-October / 2029-September") is None
    assert check_grad_tag("2028 / 2029") is None
    assert check_grad_tag("2028", "Open to freshmen and sophomores.") is None
    assert check_grad_tag(None) is None


def test_location():
    from filter import check_location
    assert check_location("Amsterdam, Netherlands")
    assert check_location("Remote", "", "https://careers.example.nl/jobs/1")
    assert check_location("Remote (US)", "", "https://careers.example.nl/jobs/1") is None
    assert check_location("Austin, TX", "", "https://jobs.example.de/x") is None
    assert check_location("New York, NY") is None
    assert check_location("Indiana, United States", "", "https://bimbuildings.nl/werken-bij/vacature-x", "Wij zoeken een stagiair in Delft.")
    assert check_location("United States", "", "https://volunteers-jerseystem.icims.com/jobs/1584/job")
    assert check_location("Remote", "", "https://jobs.example.de/x", "This role is remote within the USA.") is None


TITLES_FAIL = ["Senior Staff Software Engineer, Intern Program", "IT/OT Intern", "Creative Developer Intern",
               "Software Engineering Intern (Unpaid)", "Infrastructure Engineering Intern - Civil / Mechanical", "Volunteer Web Developer Intern",
               "WEB DEVELOPMENT WINTER/SPRING INTERNSHIP, NO SOFTWARE DEVELOPMENT CONTENT",
               "Software Development Co-Op - Spring 2027", "Internship, Software Engineer (Fall 2026/Winter 2027)",
               "Software Engineering Intern - Full-time Internship (Jan - June 2027)", "Manufacturing Software Engineer Intern - Winter 2027",
               "Quantitative Research Intern", "Research Scientist Intern, LLMs", "Embedded Software Intern",
               "FPGA Engineering Intern", "Linux Kernel Intern", "Firmware Engineer Intern", "ML Research Intern"]
TITLES_PASS = ["Software Engineer Intern - IT Infrastructure", "Staff Software Engineering Intern Program",
               "Intern/Co-op - Digital/Information Technology (Summer 2027)", "Software Engineer Intern (Spring/Summer 2027)",
               "Software Engineering Intern", "Frontend Engineer Intern", "Explore Intern (Freshman/Sophomore)"]


def test_titles():
    for t in TITLES_FAIL:
        assert check_text("", t), t
    for t in TITLES_PASS:
        assert check_text("", t) is None, (t, check_text("", t))


def test_pass():
    for t in PASS:
        assert check_text(t, T) is None, (t, check_text(t, T))


def test_fail():
    for t, needle in FAIL.items():
        r = check_text(t, T)
        assert r and needle.lower() in r.lower(), (t, r)


if __name__ == "__main__":
    test_pass(); test_fail(); test_titles(); test_location(); test_grad_tag(); test_grad_text(); print("ok")
