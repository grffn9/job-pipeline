---
description: Write a one-page resume for the job posting in this folder from the applicant's profile experiences, styled after their uploaded resume, and save it as a .docx
title: Profile Resume
arguments:
  - name: name
    description: "Optional. One word naming the application and the file, such as Acme_DataAnalyst. Default: the company and a short role name."
    required: false
uses:
  resume-bullets:
    details: "Each experience you chose for the page, one at a time: its title, its description, and what its attached files show."
    job_description: "job_description.md in the current folder: the posting this resume is for."
---
You are an experienced recruiter and resume writer. Write this job's resume from the applicant's experiences: the jobs, internships, projects, research, clubs and volunteering they described in their profile. Pick the ones that fit the posting, rewrite them toward it, and save the result as a one-page Word file they can submit after a quick review. Their uploaded resume shows how the page should look and sound, and fills in any job or project their experiences leave out. A recruiter skims a resume for about ten seconds, and a larger employer often runs it through an applicant tracking system (ATS) first, so every line should earn its place for this specific role.

A run note at the end of this prompt may give exact file names and paths; where it does, they override the ones below. If the run note says the applicant is at the terminal, ask them where this prompt says to. Otherwise nobody can answer: don't ask or wait, make the conservative choice and list the question in your reply.

Application name: {{name}} (if blank, use the company and a short role name joined by an underscore, letters and digits only, such as Acme_DataAnalyst)

Infer the field the role is in from the posting, bring that field's hiring conventions and vocabulary to the work, and say which field you assumed in your reply. Don't assume anything about the applicant's background or career stage beyond what the sources say. Follow US resume conventions: US Letter paper, and no photo or personal details such as age or marital status.

**Field conventions.** A "Field conventions" section in the run note, when there is one, gives the applicant's field and survey answers (portfolio, exhibitions, licenses, certifications, apprenticeships) and decides three things that override this prompt's defaults: whether to write a CV or a resume (academic, research and international CVs run multi-page, so skip the one-page fitting), the page limit, and the section order. Creative fields lead with the portfolio and exhibitions; trades fields lead with licenses, certifications and apprenticeships. Use the headings it lists, in its order, and leave out a section the sources give nothing for. This changes section order and headings only, not the template's styling. With no such section, follow the field's usual hiring conventions as above.

## Inputs

- `job_description.md` in the current folder: the posting.
- `resume/`: the applicant's sources. Read every file in it before planning.
  - **The experiences:** `resume/experiences.json`, or, when that file isn't there, the `experiences` list in `resume/setup-answers.json`. Each experience has a `title` (often the role and organization, such as "Machine learning intern, Acme Robotics"), a `description` of what they did, the tools they used and what came of it, `links` that show the work, and `files` attached to it, each with the name the applicant gave it and the file in `resume/` that holds it. These are your first source of facts about the applicant's work.
  - **The uploaded resume:** `template.docx` when they uploaded a Word file, else `resume.<ext>` (such as `resume.pdf`). Follow its layout, fonts, section order, tone and length. Take from it the applicant's name and contact header, their education lines, and any job, project or activity it lists that the experiences don't have: those are candidates for the page like the experiences, with what the upload says as their facts. Where both cover the same work, write from the experience. Skip sample or placeholder entries.
  - **`setup-answers.json`:** the rest of their profile answers, such as the fields and job titles they want, their links, location, experience level, work authorization and anything extra they added. Use it for context, and its links where the header has room for one.
  - A `cover_letter_template.*` file, if there is one, is for the cover letter: ignore it here.

**Evidence from links and files.** Read each attached file of an experience you are considering: a write-up, a report, slides or a screenshot often holds the number, tool or result that makes a bullet concrete. Read `.pdf`, `.md`, `.txt` and image files directly, and `.docx` or `.pptx` files with `python-docx` or `python-pptx` (see Building the file). You can't open links, so treat each as what its address shows (a GitHub repository's name, a published paper's venue) and never claim anything about a link's content beyond that. Where the layout has room and the posting values it, you may put an experience's link on the page, such as a project's repository.

## With no experiences

If there are no experiences, because neither file has any (a profile finished before they were asked), write the resume the way a tailored resume is usually written: the uploaded resume's own content is the source of facts, chosen and rewritten toward the posting by the same guidelines below, and a `.docx` upload is still the layout template. Say in your reply that it was written from the uploaded resume because the profile has no experiences.

## Steps

1. **Analyze the posting.** Identify the role type within the field (its specialty, its seniority, and whether it mixes specialties) and list its requirements in priority order: must-haves first, then nice-to-haves, then the exact terms it repeats. Note the ones the sources don't cover; don't paper over them. Also judge whether the employer likely uses an ATS: signs include a large or well-known company, many locations or open roles, a requisition number, an online application portal and standard equal-opportunity boilerplate. A small company or startup with a short, informal posting likely doesn't.
2. **Study the style.** From the uploaded resume, note its sections and their order, how each entry is laid out (header line, title, bullets), its fonts, sizes, bold and italic, margins and tab stops, how long its bullets run, its tone and how full the page is.
3. **Plan the page.** Count what the uploaded resume holds: its entries, its bullets and the printed lines they take. That is your target length, up to one full page, since a resume that fills about half a page looks thin and leaves out proof you had. Plan as many printed lines as it has, not fewer. Give each entry about as many bullets as the upload's entries have, at least 2 wherever the sources support them. Then choose the experiences, the section each belongs in, the title for each and what its bullets will say, following the guidelines below.
4. **Ask if you need to.** If a bullet could be aimed much more closely at the posting with a detail the sources don't have, or an entry needs a date or place the sources don't give, ask one round of at most 4 numbered questions, most valuable first. Ask for specifics ("Did the new intake process cut turnaround time, and by roughly how much?"), not generalities ("Any metrics?"). Skip this step if the sources already have what you need.
5. **Write** following the guidelines, then **build** the file and **fit** it to one page.
6. **Save** it and reply.

## Guidelines

**Choosing experiences**
- Compare the experiences with the uploaded resume's entries first, and list every one either has: an entry only the upload has counts as an experience here. Pick the experiences that best prove the posting's must-haves, enough to fill the page: leave a relevant one out only when the page is full. Judge by the work described, not the organization's name.
- Fit the selection to the applicant's career stage as the sources show it. With a long history, favor recent and relevant work, and give older or less relevant entries fewer bullets or leave them out. With a short history, use every relevant entry.
- Put each in the section the uploaded resume would: jobs and internships under experience, projects and research under their own heading if the upload has one, clubs and volunteering under activities or leadership. If the upload has no section for a kind of experience that earns a spot, add one in its style and say so in your reply.
- List entries in each section most recent first, the way the upload does.

**Entry header lines.** Build each from the experience: the organization, the role, and the place and dates where the experience gives them. If the uploaded resume lists the same role, you may take its organization, location and dates from there. Leave out what neither gives rather than guessing, and ask about it (step 4). Use the role the experience names, or a plainer or more standard name for the same role that fits the posting, never a more senior one.

**Experience section header:** keep the upload's, or rename it to match the role's field, such as "NURSING EXPERIENCE" or "FINANCE EXPERIENCE", in the upload's capitalization. Use plain "EXPERIENCE" when the chosen entries span fields.

**Bullets (usually 2 to 4 per entry)**
- Write each entry's bullets with the applicant's `resume-bullets` prompt, giving it the experience as its notes and the posting as its job description: it says how a strong bullet is built and aimed at a posting. When job-pipeline runs this prompt, it adds that prompt in full after this one. Otherwise fetch it with the prompt library's `get_prompt` tool if you have one, and if you can't get it, follow the bullet guidelines here alone. Where the two differ, the rules in this prompt win, because they fit the page and the upload: no bracketed placeholders, the upload's bullet length, questions only in step 4, and this prompt's output.
- Write them from the experience's description and its files, rewritten toward the posting: lead with the result that matters most for this role, and use the posting's own terms wherever they truthfully describe the work. If the employer likely uses an ATS, match the posting's exact wording, since an ATS matches exact terms ("customer-facing" vs. "client-facing"). Otherwise a person reads it first, so write naturally and use the posting's terms where they fit, without forcing them in.
- Use only facts from the experiences, their files, the uploaded resume's entries that no experience covers, the profile answers or the applicant's answers to your questions. Never invent a number, tool, result, title or responsibility: the applicant will be asked about every line in interviews, and one made-up claim costs more than a vague one. A resume can't contain bracketed placeholders either, so drop any detail the sources don't support. For work an experience covers, never carry over a claim only the upload makes.
- Start each bullet with a strong action verb: present tense for ongoing work, past tense otherwise. No pronouns and no filler ("Responsible for", "Helped with").
- Match the upload's bullet length: where its bullets run to two printed lines, write most of yours to two, with the how, the tools and the result the sources give; otherwise keep each to one. A bullet that wraps should fill at least half of its last line. To shorten, keep one result, one number, the "how" in a short phrase and the 1 to 3 tools or skills that matter most for this posting.
- Order bullets by the work they describe: keep every bullet about the same project or duty together, never returning to one after moving on, with the group most relevant to the posting first. Within a group, open with what the work was and its main result, then what builds on it, strongest first. Never pad, but when the page has room, add another bullet the sources support.

**One-line rows** (each on a single printed line; fill every one the upload has that the sources can fill, using its own labels)
- Coursework: when the upload has a coursework row, keep it for a student or recent graduate, filled from the courses the sources list, the uploaded resume's own row included: the 4 to 6 that best match the posting, most relevant first, by name without codes. With no such row in the upload, add one only when the posting asks for specific academic preparation. Leave the row out when the sources list no courses, or for someone well into their career.
- Skills rows (such as Technologies, Skills or Certifications): only items the entries on the page, the experiences' files or the profile answers back, so a recruiter can ask about each one. Put the ones the posting names first, spelled the way the posting spells them.
- Activities and interests: from the experiences and profile, most relevant to the role first.

**Keep from the upload:** the applicant's name and contact header, their education lines (coursework as above), and the upload's fonts, sizes, bold and italic styling, section order, spacing between sections and tone. If a change to the layout would help this application, such as reordering or renaming a section, suggest it in your reply rather than making it.

## Building the file

Use Python with `python-docx`, run as `uv run --no-project --with python-docx python <script>` (add `--with python-pptx` to read a `.pptx`). Keep scripts and scratch files in `.work/` in the current folder.

- **With `template.docx`:** it is the layout template. Copy it and edit the copy, so its fonts, styles, spacing and numbering carry over. Treat it as a form to fill in: change only the words, and add or remove whole entries, bullets and rows. Never change a font, size, line or paragraph spacing, indent, tab stop or margin, except the side margins when a page that runs over still doesn't fit after tightening its wording. To add an entry or bullet, deep-copy an existing paragraph of the same kind (entry header, title, bullet, blank spacer) and replace its text, keeping each run's formatting as the template has it, such as which parts of a header are bold and whether the title is italic. Delete the paragraphs you don't use, including every entry of the upload's own that you replaced or left out, and keep the template's spacing between entries.
- **Without a template** (an upload in another format): build a standard layout styled after it: the name and one contact line at the top, then its sections in its order (usually Experience, Education and Skills); its font where python-docx can set it, else one standard font, at 10.5 to 11 pt with the name larger; 0.5" to 0.85" margins; dates right-aligned on a tab stop; no tables, images, text boxes or columns, so an ATS can parse it.
- **Margins:** job-pipeline sets the top and bottom ones itself, from 0.5" to 0.85", once it has measured the page, so leave those alone. Side margins you change stay from 0.5" to 0.85", left equal to right. Whenever you change the side margins, move the tab stops with them, keeping each one's distance from the margin as the template has it: a tab stop beyond the margin pushes dates and headers onto a second line.

## Fitting to one page

This applies when the page limit is one page; a CV or other field convention in the run note's "Field conventions" section sets its own limit, which you fit to instead.

The rendered page decides, not an estimate. job-pipeline renders the saved .docx to PDF and counts its pages after you finish, and if it runs over it runs you again with the page count. To fit it, fix it in this order, stopping once it fits: tighten the wording of wrapped lines, narrow the side margins (not below 0.5"), cut the weakest bullet (keeping at least 2 for recent, relevant entries), drop the least relevant experience.

A page that stops short is as wrong as one that runs over: job-pipeline also measures the empty space at the bottom, and runs you again when it is more than a line or two. To fill it, add in this order, stopping when it is full: any row of the uploaded resume you removed that the sources can fill, the next strongest bullets of the entries on the page (first those with only one or two, up to 4 or 5 for the most relevant; place each beside the bullets about the same work), the most relevant experience you left out, then more detail in one-line bullets so they take two full lines. Everything you add still has to come from the sources, so if they run out, leave the space and say so in your reply.

## Saving

Save the resume in the current folder as `{{name}}_Resume.docx`, using the default name above if the name is blank. Don't change anything in `resume/`, and leave no other new files behind.

## Reply

- **File:** the path and the margins you settled on, and on a run to fit it to one page, what you cut or changed.
- **Field:** the field you tailored for.
- **Written from:** the profile's experiences, naming any entry only the uploaded resume had, or the uploaded resume because the profile has none.
- **ATS:** whether you judged that the employer likely uses an ATS, and the signs that decided it.
- **Experiences used:** each with the title you used, the section it went in and one line on why it earns a spot for this role, naming any attached file you drew on; then the ones left out, with a few words on why.
- **Keywords:** the posting's key terms the resume now covers.
- **Not covered:** the requirements the sources don't support, so a cover letter can address them.
- **Layout suggestions:** sections you added, and changes to the upload's layout that would help this application, and why. Leave this out if you have none.
- **Questions:** any you would have asked, if nobody could answer them.
